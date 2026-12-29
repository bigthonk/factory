"""Handoff checks against live disposable readers and recipients that share one version."""
import io
import json
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

from integrations.exograph.runtime_status.continuity import WITHHELD, compare_use
from integrations.exograph.runtime_status.evidence import Approval, Revision
from workers.assignment_evidence import serialize
from workers.assignment_evidence.briefing import INCOMPLETE
from workers.memory.reuse import NOTICE, READS, REJECTED, Decision, Serving, Use, consume
from workers.memory.reuse_demo import (
    MAX_AGE, READER, REBUILT, RECORDS, Bench, briefed, main, recipient, replaced)

CAPTURE = ("identity", "scope", "revision")
SAMPLE = ("session", "image", "revision")
TICKET = "Nine items of eight units."


def serving(reader, authorized=True):
    return Serving(authorized, reader.process, reader.connection, reader.image)


class Case(unittest.TestCase):
    def bench(self, **options):
        bench = Bench(**options)
        self.addCleanup(bench.__exit__, None, None, None)
        return bench

    def shown(self, decision):
        """Send the decision's request to a fresh recipient and return what it saw."""
        digest, visible = recipient(decision.request)
        self.assertEqual(visible.pop("ticket"), TICKET)
        return digest, visible

    def held_back(self, decision, state, reason, reads=(), notice=None):
        self.assertEqual((decision.state, decision.reason, decision.refresh),
                         (state, reason, tuple(read for read in READS if read in reads)))
        self.assertEqual(decision.text, "")
        fields = dict(decision.request.untrusted)
        self.assertFalse({"memory_brief", "memory_review", "evidence_references"} & set(fields))
        self.assertEqual(fields.get(NOTICE), notice)
        self.assertEqual(replace(decision.request, untrusted=()),
                         replace(self.saved, untrusted=()))


class DisposableTests(Case):
    def setUp(self):
        self.live = self.bench()
        self.reader, self.receipt, self.before = briefed(self.live)
        self.saved = self.live.saved

    def test_the_packet_is_the_one_the_assignment_workflow_approves(self):
        fields = dict(self.saved.untrusted)
        self.assertEqual(sorted(fields), ["memory_brief", "memory_review", "ticket"])
        self.assertEqual(json.loads(fields["memory_review"]),
                         dict(repository="sample/pools", revision="r2", expires_at=150))
        self.assertEqual(json.loads(fields["memory_brief"])["source"], "handoff:7")
        self.assertEqual((self.receipt.delivery.delivered, self.receipt.delivery.records),
                         (True, (7,)))

    def test_unchanged_reader_returns_the_saved_packet(self):
        decision = self.live.hand_off(self.receipt, self.before,
                                      self.live.sample(self.reader, 100), self.reader, now=100)
        self.assertEqual(decision.summary(), dict(state="actionable", reason="confirmed",
                                                  refresh=[]))
        self.assertIs(decision.request, self.saved)
        self.assertEqual(decision.text, dict(self.saved.untrusted)["memory_brief"])
        digest, visible = self.shown(decision)
        self.assertEqual(digest, self.receipt.digest)
        self.assertEqual(visible, dict(self.saved.untrusted[1:]))

    def test_same_version_replacement_inherits_no_clearance(self):
        bench, first = self.live, self.reader
        cleared = bench.sample(first, 100)
        kept = compare_use(self.before, cleared, receipt=self.receipt.delivery, now=100,
                           max_age=MAX_AGE)
        self.assertEqual(kept["continuity"], "confirmed")
        first.stop()
        with self.assertRaises(RuntimeError):
            first.ask("status")
        for source, same_image in ((READER, True), (REBUILT, False)):
            other = bench.start(source)
            bench.selected = other.image  # The launcher now selects the build that is attached.
            self.assertEqual(other.ask("status")["version"], self.receipt.delivery.version)
            self.assertEqual(other.image == first.image, same_image)

            # The comparison that cleared the first reader says nothing about this one.
            decision = consume(self.saved, receipt=self.receipt, comparison=kept, action=cleared,
                               serving=serving(other), now=100, max_age=MAX_AGE)
            self.held_back(decision, Use.REFRESH, "comparison_unbound", SAMPLE + CAPTURE,
                           INCOMPLETE)

            # A fresh comparison sees the switch. The old receipt was shown to the old reader.
            decision = bench.hand_off(self.receipt, self.before, bench.sample(other, 100),
                                      other, now=100)
            self.held_back(decision, Use.REFRESH, "reader_changed", CAPTURE, INCOMPLETE)
            self.assertEqual(self.shown(decision)[1], {NOTICE: INCOMPLETE})

            # Two samples on the new pipe agree with each other, and the old receipt still
            # looks current. The comparison alone would clear it.
            before, action = bench.sample(other, 99), bench.sample(other, 100)
            alone = compare_use(before, action, receipt=self.receipt.delivery, now=100,
                                max_age=MAX_AGE)
            self.assertEqual(alone["continuity"], "confirmed")
            decision = bench.hand_off(self.receipt, before, action, other, now=100)
            self.held_back(decision, Use.REFRESH, "reader_changed", CAPTURE, INCOMPLETE)
            # Relabelling the receipt is a launcher error this cannot see. Leaving the
            # connection unknown is caught.
            unbound = replace(self.receipt, process=None)
            decision = bench.hand_off(unbound, before, action, other, now=100)
            self.held_back(decision, Use.REFRESH, "receipt_unbound", CAPTURE, INCOMPLETE)

            # Identity, scope and revisions that this reader itself answers clear it.
            receipt, before = bench.deliver(other, 101), bench.sample(other, 102)
            self.assertEqual((receipt.digest, receipt.briefed),
                             (self.receipt.digest, self.receipt.briefed))
            decision = bench.hand_off(receipt, before, bench.sample(other, 103), other, now=103)
            self.assertEqual(decision.state, Use.ACTIONABLE)
            self.assertEqual(self.shown(decision), (self.receipt.digest,
                                                    dict(self.saved.untrusted[1:])))
            # That clearance in turn does not reach back to the first reader.
            decision = bench.hand_off(receipt, before, bench.sample(other, 103), first, now=103)
            self.assertEqual(decision.reason, "comparison_unbound")
            other.stop()

    def test_a_replacement_answers_for_its_own_identity_scope_and_revision(self):
        other_note = [RECORDS["lines"][0].replace(" 7 ", " 9 ")]
        for records, state, reason, reads in (
                (dict(), Use.ACTIONABLE, "confirmed", ()),
                (dict(identity="agent:other-reader"), Use.REJECTED, "runtime_incompatible", ()),
                (dict(vault="team/other"), Use.REJECTED, "runtime_incompatible", ()),
                (dict(version="1.0.0"), Use.REJECTED, "runtime_incompatible", ()),
                (dict(version="0.1.0"), Use.REJECTED, "runtime_stale", ()),
                (dict(served=["superseded"]), Use.REJECTED, "revision_stale", ()),
                (dict(lines=other_note), Use.REFRESH, "receipt_unconfirmed", CAPTURE),
                (dict(lines=[]), Use.REFRESH, "receipt_unconfirmed", CAPTURE)):
            with self.subTest(records=records):
                bench = self.bench()
                decision = replaced(bench, refresh=True, **records)
                self.saved = bench.saved
                if state is Use.ACTIONABLE:
                    self.assertEqual(decision.summary()["state"], "actionable")
                    continue
                notice = REJECTED if state is Use.REJECTED else INCOMPLETE
                self.held_back(decision, state, reason, reads, notice)
                self.assertEqual(self.shown(decision)[1], {NOTICE: notice})

    def test_reconnecting_to_a_build_nobody_selected_is_a_negative_result(self):
        for options, state, reason, reads, notice in (
                (dict(), Use.REJECTED, "image_unselected", (), REJECTED),
                (dict(select=True), Use.REFRESH, "reader_changed", CAPTURE, INCOMPLETE)):
            bench = self.bench()
            decision = replaced(bench, REBUILT, **options)
            self.saved = bench.saved
            self.held_back(decision, state, reason, reads, notice)
        self.assertEqual(replaced(self.bench(), REBUILT, select=True, refresh=True).state,
                         Use.ACTIONABLE)

    def test_stale_evidence_is_rejected_and_names_no_read(self):
        bench = self.bench()
        reader, receipt, before = briefed(bench, served=["measured", "superseded"])
        self.saved = bench.saved
        decision = bench.hand_off(receipt, before, bench.sample(reader, 100), reader, now=100)
        self.held_back(decision, Use.REJECTED, "revision_stale", (), REJECTED)
        self.assertEqual(self.shown(decision)[1], {NOTICE: REJECTED})

        # The reader is unchanged, but the support behind the references moved on.
        bench, reader, self.saved = self.live, self.reader, self.live.saved
        approval, = bench.approvals
        for heads, approvals, reason in (
                ((Revision(7, "later", "verified"),), bench.approvals, "support_stale"),
                ((Revision(7, "measured", "withdrawn"),), bench.approvals, "support_stale"),
                # Approved again after the delivery at 96, for the same or another revision.
                (bench.heads, (replace(approval, approved_at=98),), "approval_changed"),
                ((Revision(7, "later", "verified"),), (Approval(7, "later", 98, 150),),
                 "approval_changed")):
            bench.heads, bench.approvals = heads, approvals
            decision = bench.hand_off(self.receipt, self.before, bench.sample(reader, 100),
                                      reader, now=100)
            self.held_back(decision, Use.REJECTED, reason, (), REJECTED)
        bench.heads, bench.approvals = (Revision(7, "measured", "verified"),), (approval,)
        before, action = bench.sample(reader, 104), bench.sample(reader, 105)
        self.assertEqual(bench.hand_off(self.receipt, before, action, reader, now=105).state,
                         Use.ACTIONABLE)
        bench.approvals = (replace(approval, expires_at=160),)  # Extended before it ran out.
        before, action = bench.sample(reader, 104), bench.sample(reader, 105)
        decision = bench.hand_off(self.receipt, before, action, reader, now=105)
        self.held_back(decision, Use.REJECTED, "approval_changed", (), REJECTED)

    def test_a_reapproval_is_not_forgotten_by_a_later_capture(self):
        bench, first = self.live, self.reader
        first.stop()
        other = bench.start(served=["later"])
        bench.heads = (Revision(7, "later", "verified"),)
        bench.approvals = (Approval(7, "later", 100, 150),)  # After the briefing at 96.
        receipt = bench.deliver(other, 101)
        before, action = bench.sample(other, 102), bench.sample(other, 103)
        alone = compare_use(before, action, receipt=receipt.delivery, now=103, max_age=MAX_AGE)
        self.assertEqual(alone["preflight"]["data"], "current")
        self.assertEqual(alone["changes"]["approvals"], "same")
        self.assertEqual(alone["continuity"], "confirmed")
        self.assertIs(receipt.briefed, self.receipt.briefed)
        decision = bench.hand_off(receipt, before, action, other, now=103)
        self.held_back(decision, Use.REJECTED, "approval_changed", (), REJECTED)

    def test_a_refresh_cannot_move_the_packet_or_its_scope(self):
        # The saved request is edited to outlive its review, then delivered again.
        bench = self.bench(review_expires=100)
        first, receipt, before = briefed(bench)
        original, self.saved = bench.saved, bench.saved
        fields = dict(original.untrusted)
        scope = dict(json.loads(fields["memory_review"]), expires_at=150)
        fields["memory_review"] = json.dumps(scope)
        first.stop()
        other = bench.start()
        bench.saved = replace(original, untrusted=tuple(fields.items()))
        receipt, before = bench.deliver(other, 101), bench.sample(other, 102)
        self.assertTrue(receipt.delivery.delivered)
        decision = bench.hand_off(receipt, before, bench.sample(other, 103), other, now=103)
        self.held_back(decision, Use.REJECTED, "packet_changed", (), REJECTED)
        bench.saved = original
        decision = bench.hand_off(receipt, before, bench.sample(other, 103), other, now=103)
        self.held_back(decision, Use.REJECTED, "review_expired", (), REJECTED)

        # The launcher's target and the replacement agree on a vault nobody reviewed.
        bench, first, self.saved = self.live, self.reader, self.live.saved
        first.stop()
        bench.target = replace(bench.target, vault="team/other")
        other = bench.start(vault="team/other")
        receipt, before = bench.deliver(other, 101), bench.sample(other, 102)
        action = bench.sample(other, 103)
        alone = compare_use(before, action, receipt=receipt.delivery, now=103, max_age=MAX_AGE)
        self.assertEqual(alone["continuity"], "confirmed")
        decision = bench.hand_off(receipt, before, action, other, now=103)
        self.held_back(decision, Use.REJECTED, "binding_changed", (), REJECTED)
        for change in (dict(assignment_id="job-b"),
                       dict(assignment=replace(action.assignment, command="call"))):
            decision = bench.hand_off(receipt, before, replace(action, **change), other, now=103)
            self.assertEqual((decision.state, decision.reason),
                             (Use.REJECTED, "binding_changed"))

    def test_the_review_in_the_packet_runs_out_on_its_own(self):
        for expires, state, reason in ((101, Use.ACTIONABLE, "confirmed"),
                                       (100, Use.REJECTED, "review_expired")):
            bench = self.bench(review_expires=expires)
            reader, receipt, before = briefed(bench)
            self.assertEqual(bench.approvals[0].expires_at, 150)
            self.assertEqual(json.loads(dict(bench.saved.untrusted)["memory_review"])
                             ["expires_at"], expires)
            decision = bench.hand_off(receipt, before, bench.sample(reader, 100), reader, now=100)
            self.assertEqual((decision.state, decision.reason), (state, reason))
            if state is Use.REJECTED:
                self.saved = bench.saved
                self.held_back(decision, state, reason, (), REJECTED)
                self.assertEqual(self.shown(decision)[1], {NOTICE: REJECTED})

    def test_denied_access_shows_the_recipient_nothing(self):
        bench, reader = self.live, self.reader
        action = bench.sample(reader, 100)
        for authorized, reason in ((False, "access_withdrawn"), (None, "access_unconfirmed")):
            decision = bench.hand_off(self.receipt, self.before, action, reader, now=100,
                                      authorized=authorized)
            self.held_back(decision, Use.WITHHELD, reason)
            self.assertEqual(serialize(decision.request), serialize(bench.original))
            digest, visible = self.shown(decision)
            self.assertEqual(visible, {})
            self.assertNotEqual(digest, self.receipt.digest)

    def test_demo_prints_fixed_words_only(self):
        output = io.StringIO()
        with redirect_stdout(output):
            main()
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([(row["case"], row["state"], row["reason"], row["refresh"],
                           row["recipient"]["references"], row["recipient"]["notice"])
                          for row in rows], [
            ("unchanged", "actionable", "confirmed", [], 1, None),
            ("same_version_replacement", "refresh", "reader_changed", list(CAPTURE), 0, INCOMPLETE),
            ("replacement_refreshed", "actionable", "confirmed", [], 1, None),
            ("replacement_other_identity", "rejected", "runtime_incompatible", [], 0, REJECTED),
            ("newly_selected_build", "refresh", "reader_changed", list(CAPTURE), 0, INCOMPLETE),
            ("unselected_build", "rejected", "image_unselected", [], 0, REJECTED),
            ("stale_evidence", "rejected", "revision_stale", [], 0, REJECTED),
            ("unknown_image", "refresh", "image_unknown", ["image"], 0, INCOMPLETE),
            ("denied", "withheld", "access_withdrawn", [], 0, None)])
        for value in ("attempt-a", "launch-", "pipe-", "handoff:", "measured", "smoke"):
            self.assertNotIn(value, output.getvalue())
        guide = Path(__file__).with_name("README.md").read_text(encoding="utf-8")
        self.assertIn("```text\n" + output.getvalue() + "```", guide)


class RuleTests(Case):
    """One confirmed handoff, then one input changed at a time."""

    @classmethod
    def setUpClass(cls):
        cls.live = Bench()
        cls.addClassCleanup(cls.live.__exit__, None, None, None)
        cls.reader, cls.receipt, cls.before = briefed(cls.live)
        cls.saved = cls.live.saved
        cls.action = cls.live.sample(cls.reader, 100)
        cls.comparison = compare_use(cls.before, cls.action, receipt=cls.receipt.delivery,
                                     now=100, max_age=MAX_AGE)

    def decide(self, saved=None, **changes):
        inputs = dict(receipt=self.receipt, comparison=self.comparison, action=self.action,
                      serving=serving(self.reader), now=100, max_age=MAX_AGE)
        return consume(saved or self.saved, **{**inputs, **changes})

    def with_check(self, section, name, value, continuity="broken"):
        comparison = deepcopy(self.comparison)
        comparison[section][name] = value
        return self.decide(comparison=dict(comparison, continuity=continuity))

    def test_baseline_is_actionable(self):
        self.assertEqual(self.comparison["continuity"], "confirmed")
        self.assertEqual(self.decide().state, Use.ACTIONABLE)

    def test_every_failed_or_missing_check_holds_the_references_back(self):
        switch = (Use.REFRESH, "reader_changed", CAPTURE)
        image = (Use.REFRESH, "image_unknown", ("image",))
        revision = (Use.REFRESH, "revision_unknown", ("revision",))
        capture = (Use.REFRESH, "receipt_unconfirmed", CAPTURE)
        command = {"unsupported": (Use.REJECTED, "command_unsupported", ()), "unknown": image}
        row = dict(
            probe=command, capability=command,
            image={"stale": (Use.REJECTED, "image_unselected", ()), "unknown": image},
            runtime={"incompatible": (Use.REJECTED, "runtime_incompatible", ()),
                     "disabled": (Use.REJECTED, "memory_disabled", ()),
                     "stale": capture, "unknown": capture, "reachable_unverified": capture},
            data={"stale": (Use.REJECTED, "support_stale", ()), "unknown": revision},
            served={"stale": (Use.REJECTED, "revision_stale", ()), "unknown": revision})
        session = (Use.REFRESH, "session_unknown", ("session",))
        expected = dict(preflight=row, action=row, changes=dict(
            process={"changed": switch, "unknown": session},
            connection={"changed": switch, "unknown": session},
            selection={"changed": switch, "unknown": image},
            image={"changed": switch, "unknown": image},
            revision={"changed": (Use.REJECTED, "revision_changed", ()), "unknown": revision},
            approvals={"changed": (Use.REJECTED, "approval_changed", ()), "unknown": revision}))
        for section, checks in expected.items():
            self.assertEqual(set(checks), set(self.comparison[section]))
            for name, values in checks.items():
                for value, (state, reason, reads) in values.items():
                    # Even a comparison that still calls itself confirmed is not believed.
                    for continuity in ("broken", "unknown", "confirmed"):
                        with self.subTest(section=section, check=name, value=value):
                            decision = self.with_check(section, name, value, continuity)
                            notice = REJECTED if state is Use.REJECTED else INCOMPLETE
                            self.held_back(decision, state, reason, reads, notice)
                with self.subTest(section=section, check=name, value="new word"):
                    self.assertEqual(self.with_check(section, name, "new word").state,
                                     Use.REFRESH)

    def test_a_failure_outranks_a_gap_and_gaps_add_up(self):
        comparison = deepcopy(self.comparison)
        comparison["changes"].update(process="changed", image="unknown")
        comparison["action"]["image"] = "unknown"
        decision = self.decide(comparison=comparison)
        self.held_back(decision, Use.REFRESH, "reader_changed", ("image",) + CAPTURE, INCOMPLETE)
        comparison["action"]["served"] = "stale"
        self.held_back(self.decide(comparison=comparison), Use.REJECTED, "revision_stale", (),
                       REJECTED)
        # After a switch the earlier sample described another reader. Its data still counts.
        comparison = deepcopy(self.comparison)
        comparison["changes"]["process"] = "changed"
        comparison["preflight"].update(image="stale", capability="unsupported")
        self.held_back(self.decide(comparison=comparison), Use.REFRESH, "reader_changed",
                       CAPTURE, INCOMPLETE)
        comparison["preflight"]["data"] = "stale"
        self.assertEqual(self.decide(comparison=comparison).reason, "support_stale")

    def test_a_gap_never_hides_a_failure_next_to_it(self):
        delivery, briefed = self.receipt.delivery, self.receipt.briefed
        other = replace(delivery, attempt="attempt-b")
        repinned = replace(briefed, inventory=replace(
            briefed.inventory, approvals=(Approval(7, "later", 98, 150),)))
        elsewhere = (delivery.scope[0], "team/other", delivery.scope[2])
        for receipt, reason in (
                (replace(self.receipt, digest=None, delivery=other), "binding_changed"),
                (replace(self.receipt, briefed=None, delivery=other), "binding_changed"),
                (replace(self.receipt, process=None, delivery=other), "binding_changed"),
                (replace(self.receipt, delivery=replace(other, at=None)), "binding_changed"),
                (replace(self.receipt, delivery=None, digest="0" * 64), "packet_changed"),
                (replace(self.receipt, digest=None, briefed=repinned), "approval_changed"),
                (replace(self.receipt, digest=None,
                         delivery=replace(delivery, identity="agent:other-reader")),
                 "runtime_incompatible"),
                # A capture without a release still shows whose it is and where it read.
                (replace(self.receipt, delivery=replace(delivery, version=None,
                                                        identity="agent:other-reader")),
                 "runtime_incompatible"),
                (replace(self.receipt, delivery=replace(delivery, version=None,
                                                        scope=elsewhere)),
                 "runtime_incompatible"),
                (replace(self.receipt, delivery=replace(delivery, at=None, scope=elsewhere)),
                 "runtime_incompatible"),
                (replace(self.receipt, delivery=replace(delivery, identity=None,
                                                        version="1.0.0")),
                 "runtime_incompatible"),
                (replace(self.receipt, delivery=replace(delivery, at=None, version="0.1.0")),
                 "runtime_stale"),
                (replace(self.receipt, delivery=replace(delivery, scope=None, version="0.1.0")),
                 "runtime_stale"),
                # Unreadable pins leave the job, scope and command of the briefing readable.
                (replace(self.receipt, briefed=replace(
                    briefed, assignment_id="job-b",
                    inventory=replace(briefed.inventory, approvals=()))), "binding_changed"),
                (replace(self.receipt, briefed=replace(
                    briefed, inventory=None, assignment=replace(
                        briefed.assignment,
                        target=replace(briefed.assignment.target, vault="team/other")))),
                 "binding_changed")):
            self.held_back(self.decide(receipt=receipt), Use.REJECTED, reason, (), REJECTED)

        # Without a preflight sample nothing can be joined. The action sample still shows
        # what the serving reader cannot do, serves or runs.
        unjoined = compare_use(None, self.action, receipt=delivery, now=100, max_age=MAX_AGE)
        self.assertEqual(unjoined, dict(continuity="unknown", reason="missing_sample"))
        self.held_back(self.decide(comparison=unjoined), Use.REFRESH, "missing_sample", SAMPLE,
                       INCOMPLETE)
        action, inventory = self.action, self.action.inventory
        rebuilt = replace(self.reader.image, sha256="c" * 64)
        for sample, reason in (
                (replace(action, reader=replace(action.reader, supported=False)),
                 "command_unsupported"),
                (replace(action, served=((7, "superseded"),)), "revision_stale"),
                (replace(action, served=((7, "superseded"), "unreadable")), "revision_stale"),
                (replace(action, inventory=replace(
                    inventory, revisions=(Revision(7, "measured", "withdrawn"),))),
                 "support_stale"),
                (replace(action, inventory=replace(
                    inventory, revisions=(Revision(7, "later", "verified"),))),
                 "support_stale"),
                (replace(action, inventory=replace(
                    inventory, approvals=(Approval(7, "measured", 98, 150),))),
                 "approval_changed")):
            for comparison in (unjoined, None, dict(continuity="confirmed")):
                for receipt in (self.receipt, replace(self.receipt, delivery=None),
                                replace(self.receipt, digest=None)):
                    with self.subTest(reason=reason):
                        decision = self.decide(comparison=comparison, action=sample,
                                               receipt=receipt)
                        self.held_back(decision, Use.REJECTED, reason, (), REJECTED)
        other_image = replace(action, reader=replace(action.reader, image=rebuilt))
        decision = self.decide(comparison=unjoined, action=other_image,
                               serving=replace(serving(self.reader), image=rebuilt))
        self.held_back(decision, Use.REJECTED, "image_unselected", (), REJECTED)

    def test_a_pinned_approval_runs_out_without_any_inventory(self):
        bench = self.bench()
        bench.approvals = (replace(bench.approvals[0], expires_at=105),)
        reader, receipt, before = briefed(bench)
        self.saved = bench.saved
        for at, inventory, state, reason in ((104, True, Use.ACTIONABLE, "confirmed"),
                                             (104, False, Use.REFRESH, "revision_unknown"),
                                             (105, False, Use.REJECTED, "support_stale"),
                                             (105, True, Use.REJECTED, "support_stale")):
            before, action = bench.sample(reader, at - 1), bench.sample(reader, at)
            if not inventory:
                action = replace(action, inventory=None)
            decision = bench.hand_off(receipt, before, action, reader, now=at)
            self.assertEqual((decision.state, decision.reason), (state, reason))
            if state is Use.REJECTED:
                self.held_back(decision, state, reason, (), REJECTED)

    def test_unknown_image_stays_apart_from_withdrawn_access(self):
        blind = replace(self.action, reader=replace(self.action.reader, image=None))
        comparison = compare_use(self.before, blind, receipt=self.receipt.delivery, now=100,
                                 max_age=MAX_AGE)
        self.assertEqual(comparison["continuity"], "unknown")
        nameless = replace(serving(self.reader), image=None)
        decision = self.decide(comparison=comparison, action=blind, serving=nameless)
        self.held_back(decision, Use.REFRESH, "image_unknown", ("image",), INCOMPLETE)
        # The launcher knows the image, but the sample does not. The sample is not about it.
        decision = self.decide(comparison=comparison, action=blind)
        self.held_back(decision, Use.REFRESH, "comparison_unbound", SAMPLE, INCOMPLETE)
        # With access gone, the gap in the image is not even mentioned.
        for flag, reason in ((False, "access_withdrawn"), (None, "access_unconfirmed"),
                             (1, "access_unconfirmed")):
            decision = self.decide(comparison=comparison, action=blind,
                                   serving=replace(nameless, authorized=flag))
            self.held_back(decision, Use.WITHHELD, reason)

    def test_access_is_asked_before_anything_else(self):
        denied = replace(self.action.assignment, authorized=False)
        unknown = replace(self.action.inventory, authorized=None)
        withheld = compare_use(self.before, WITHHELD, receipt=None, now=100, max_age=MAX_AGE)
        wrong = dict(saved=replace(self.saved, id="other"), receipt=None)
        for changes, reason in (
                (dict(action=replace(self.action, assignment=denied)), "access_withdrawn"),
                (dict(action=replace(self.action, inventory=unknown)), "access_unconfirmed"),
                (dict(action=WITHHELD), "access_unconfirmed"),
                (dict(comparison=WITHHELD), "access_unconfirmed"),
                (dict(comparison=withheld), "access_unconfirmed"),
                (dict(comparison=withheld, action=WITHHELD), "access_unconfirmed"),
                (dict(serving=None), "access_unconfirmed"),
                (dict(serving=replace(serving(self.reader), authorized=False), action=WITHHELD),
                 "access_withdrawn")):
            for extra in ({}, wrong):
                decision = self.decide(**{**changes, **extra})
                self.assertEqual((decision.state, decision.reason, decision.refresh),
                                 (Use.WITHHELD, reason, ()))
                self.assertEqual(dict(decision.request.untrusted), dict(ticket=TICKET))

    def test_missing_inputs_name_the_reads_to_repeat(self):
        delivery = self.receipt.delivery
        unjoined = compare_use(self.before, None, receipt=delivery, now=100, max_age=MAX_AGE)
        self.assertEqual(unjoined, dict(continuity="unknown", reason="missing_sample"))
        late = replace(self.action, reader=replace(self.action.reader, observed_at=89))
        for changes, reason, reads in (
                (dict(comparison=None), "comparison_missing", SAMPLE),
                (dict(action=None), "comparison_missing", SAMPLE),
                (dict(comparison=dict(continuity="confirmed")), "comparison_missing", SAMPLE),
                (dict(comparison=dict(self.comparison, extra="same")), "comparison_missing",
                 SAMPLE),
                (dict(comparison=dict(self.comparison, continuity="unknown")),
                 "comparison_missing", SAMPLE),
                (dict(comparison=dict(continuity="unknown", reason="new word")),
                 "comparison_missing", SAMPLE),
                (dict(comparison=unjoined), "missing_sample", SAMPLE),
                (dict(comparison=dict(unjoined, reason="unbound_sample")), "unbound_sample",
                 SAMPLE),
                (dict(comparison=dict(unjoined, reason="invalid_sample_time")),
                 "invalid_sample_time", SAMPLE),
                (dict(action=late), "comparison_expired", SAMPLE),
                (dict(now=111), "comparison_expired", SAMPLE + CAPTURE),
                (dict(now=99), "comparison_expired", SAMPLE),
                (dict(serving=replace(serving(self.reader), process=" ")), "session_unknown",
                 ("session",) + CAPTURE),
                (dict(serving=replace(serving(self.reader), connection="pipe-9")),
                 "comparison_unbound", SAMPLE + CAPTURE),
                (dict(receipt=None), "receipt_missing", ("briefing",) + CAPTURE),
                (dict(receipt=self.receipt.delivery), "receipt_missing", ("briefing",) + CAPTURE),
                (dict(receipt=replace(self.receipt, delivery=None)), "receipt_missing", CAPTURE),
                (dict(receipt=replace(self.receipt, delivery=object())), "receipt_missing",
                 CAPTURE),
                (dict(receipt=replace(self.receipt, digest=None)), "receipt_missing",
                 ("briefing",)),
                (dict(receipt=replace(self.receipt, digest="A" * 64)), "receipt_missing",
                 ("briefing",)),
                (dict(receipt=replace(self.receipt, briefed=None)), "receipt_missing",
                 ("briefing",)),
                (dict(receipt=replace(self.receipt, briefed=replace(
                    self.before, inventory=replace(self.before.inventory, approvals=())))),
                 "receipt_missing", ("briefing",)),
                (dict(receipt=replace(self.receipt, briefed=replace(self.before, inventory=None))),
                 "receipt_missing", ("briefing",)),
                (dict(receipt=replace(self.receipt, connection="pipe-9")), "reader_changed",
                 CAPTURE),
                (dict(receipt=replace(self.receipt, delivery=replace(delivery, at=100))),
                 "comparison_unbound", SAMPLE),
                (dict(receipt=replace(self.receipt, delivery=replace(delivery, at=101))),
                 "receipt_unconfirmed", SAMPLE + CAPTURE),
                (dict(receipt=replace(self.receipt, delivery=replace(delivery, delivered=False))),
                 "receipt_unconfirmed", CAPTURE),
                (dict(receipt=replace(self.receipt, delivery=replace(delivery, version=None))),
                 "receipt_unconfirmed", CAPTURE),
                (dict(action=replace(self.action, inventory=None)), "revision_unknown",
                 ("revision",))):
            with self.subTest(reason=reason, changes=sorted(changes)):
                self.held_back(self.decide(**changes), Use.REFRESH, reason, reads, INCOMPLETE)

    def test_an_old_receipt_is_a_gap_and_an_old_release_a_failure(self):
        bench, reader = self.live, self.reader
        before, action = bench.sample(reader, 110), bench.sample(reader, 111)
        decision = bench.hand_off(self.receipt, before, action, reader, now=111)
        self.held_back(decision, Use.REFRESH, "receipt_expired", CAPTURE, INCOMPLETE)
        delivery = self.receipt.delivery
        for changes, reason in ((dict(version="0.1.0"), "runtime_stale"),
                                (dict(version="1.0.0"), "runtime_incompatible"),
                                (dict(identity="agent:other"), "runtime_incompatible"),
                                (dict(attempt="attempt-b"), "binding_changed")):
            receipt = replace(self.receipt, delivery=replace(delivery, **changes))
            self.held_back(self.decide(receipt=receipt), Use.REJECTED, reason, (), REJECTED)
            # Age does not turn a known failure of the same receipt into a gap.
            decision = bench.hand_off(receipt, before, action, reader, now=111)
            self.held_back(decision, Use.REJECTED, reason, (), REJECTED)

    def test_an_approval_that_ran_out_since_the_comparison_is_noticed(self):
        bench = self.bench()
        bench.approvals = (replace(bench.approvals[0], expires_at=105),)
        reader, receipt, before = briefed(bench)
        action = bench.sample(reader, 100)
        comparison = compare_use(before, action, receipt=receipt.delivery, now=100,
                                 max_age=MAX_AGE)
        self.assertEqual(comparison["continuity"], "confirmed")
        for now, state, reason in ((104, Use.ACTIONABLE, "confirmed"),
                                   (105, Use.REJECTED, "support_stale")):
            decision = consume(bench.saved, receipt=receipt, comparison=comparison,
                               action=action, serving=serving(reader), now=now, max_age=MAX_AGE)
            self.assertEqual((decision.state, decision.reason), (state, reason))

    def test_the_receipt_covers_exactly_the_saved_packet(self):
        saved = self.saved
        ticket, brief, review = saved.untrusted
        text = brief[1]
        scope = json.loads(review[1])
        for untrusted, reason in (
                ((ticket, ("memory_brief", text.replace("64", "65")), review), "packet_changed"),
                (saved.untrusted + (("note", "added later"),), "packet_changed"),
                ((ticket, brief, ("memory_review", json.dumps(dict(scope, expires_at=900)))),
                 "packet_changed"),
                ((ticket, brief, ("memory_review", json.dumps(dict(scope, expires_at=100)))),
                 "review_expired"),
                ((ticket, brief, ("memory_review", json.dumps(dict(scope, repository="a/b")))),
                 "binding_changed"),
                ((ticket,), "packet_unsupported"),
                ((ticket, brief), "packet_unsupported"),
                ((ticket, review), "packet_unsupported"),
                ((ticket, brief, ("memory_review", "{")), "packet_unsupported"),
                ((ticket, brief, ("memory_review", "[]")), "packet_unsupported"),
                ((ticket, brief, ("memory_review", json.dumps(dict(scope, expires_at="150")))),
                 "packet_unsupported"),
                ((ticket, brief, ("memory_review", json.dumps(dict(scope, extra=1)))),
                 "packet_unsupported"),
                ((ticket, ("evidence_references", text)), "packet_unsupported"),
                (saved.untrusted + (("evidence_references", text),), "packet_unsupported")):
            with self.subTest(reason=reason, fields=[label for label, _ in untrusted]):
                decision = self.decide(saved=replace(saved, untrusted=untrusted))
                self.assertEqual((decision.state, decision.reason), (Use.REJECTED, reason))
                visible = dict(decision.request.untrusted)
                self.assertEqual(visible.pop(NOTICE), REJECTED)
                self.assertNotIn(text, visible.values())
                self.assertLessEqual(set(visible), {"ticket", "note"})
        self.assertEqual(self.decide(saved=replace(saved, id="attempt-b")).reason,
                         "packet_changed")
        unreadable = replace(saved, untrusted=saved.untrusted + (("blob", object()),))
        self.assertEqual(self.decide(saved=unreadable).reason, "packet_changed")
        # A notice from an earlier handoff is replaced, never repeated.
        again = self.decide(saved=self.decide(comparison=None).request)
        self.assertEqual(dict(again.request.untrusted)[NOTICE], REJECTED)
        # The notice is the only thing a held-back request can add.
        bare = len(serialize(replace(saved, untrusted=(ticket,))))
        self.assertEqual(len(serialize(again.request)) - bare, 41)
        self.assertEqual(len(serialize(self.decide(comparison=None).request)) - bare, 43)

    def test_nothing_private_reaches_a_log(self):
        private = ("attempt-a", "job-a", self.reader.process, self.reader.connection,
                   self.reader.image.sha256, "measured", self.receipt.digest,
                   self.live.target.identity, dict(self.saved.untrusted)["memory_brief"],
                   "handoff:7")
        decisions = [self.decide(), self.decide(comparison=None),
                     self.with_check("action", "served", "stale"),
                     self.decide(serving=replace(serving(self.reader), authorized=False))]
        self.assertEqual([d.state for d in decisions], list(Use))
        for decision in decisions:
            self.assertIsInstance(decision, Decision)
            for value in private:
                self.assertNotIn(value, json.dumps(decision.summary()) + repr(decision))
        for item in (self.receipt, serving(self.reader)):
            self.assertNotIn(self.reader.process, repr(item))

    def test_arguments(self):
        for changes in (dict(now=True), dict(now=-1), dict(max_age=1.5), dict(max_age=None),
                        dict(saved=serialize(self.saved))):
            with self.assertRaises(ValueError):
                self.decide(**changes)
        self.assertEqual(self.decide(max_age=0).reason, "receipt_expired")


if __name__ == "__main__":
    unittest.main()
