"""Handoff checks against live disposable readers and recipients that share one version."""
import io
import json
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from integrations.exograph.preflight import Status
from integrations.exograph.preflight.capabilities import Report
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
ORIGINAL = Bench().original  # The same synthetic assignment on every bench.


def serving(reader, authorized=True):
    return Serving(authorized, reader.process, reader.connection, reader.image)


def retarget(sample, **names):
    """The same sample with other target fields, consistently in all of its parts."""
    target = replace(sample.assignment.target, **names)
    return replace(sample, assignment=replace(sample.assignment, target=target),
                   reader=replace(sample.reader, target=target),
                   inventory=replace(sample.inventory, target=target))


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
        # The task gets the original assignment and at most the one fixed notice.
        added = ((NOTICE, notice),) if notice else ()
        self.assertEqual(decision.request,
                         replace(ORIGINAL, untrusted=ORIGINAL.untrusted + added))


class DisposableTests(Case):
    def setUp(self):
        self.live = self.bench()
        self.reader, self.receipt, self.before = briefed(self.live)
        self.saved = self.live.saved

    def test_the_packet_is_the_one_the_assignment_workflow_approves(self):
        self.assertEqual(self.live.original, ORIGINAL)
        self.assertEqual(self.saved.untrusted[:1], ORIGINAL.untrusted)
        fields = dict(self.saved.untrusted)
        self.assertEqual(list(fields), ["ticket", "memory_brief", "memory_review"])
        self.assertEqual(json.loads(fields["memory_review"]),
                         dict(repository="sample/pools", revision="r2", expires_at=150))
        self.assertEqual(json.loads(fields["memory_brief"])["source"], "handoff:7")
        briefing = self.receipt.briefing
        self.assertIs(self.receipt.delivery, briefing.delivery)
        self.assertEqual((briefing.delivery.at, briefing.delivery.delivered,
                          briefing.delivery.records, briefing.sample.reader.observed_at),
                         (96, True, (7,), 99))
        self.assertEqual(briefing.digest, sha256(serialize(self.saved)).hexdigest())

    def test_unchanged_reader_returns_the_saved_packet(self):
        decision = self.live.hand_off(self.receipt, self.before,
                                      self.live.sample(self.reader, 100), self.reader, now=100)
        self.assertEqual(decision.summary(), dict(state="actionable", reason="confirmed",
                                                  refresh=[]))
        self.assertIs(decision.request, self.saved)
        self.assertEqual(decision.text, dict(self.saved.untrusted)["memory_brief"])
        digest, visible = self.shown(decision)
        self.assertEqual(digest, self.receipt.briefing.digest)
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
            decision = consume(self.saved, original=ORIGINAL, receipt=self.receipt,
                               comparison=kept, action=cleared, serving=serving(other), now=100,
                               max_age=MAX_AGE)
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
            self.assertIs(receipt.briefing, self.receipt.briefing)
            decision = bench.hand_off(receipt, before, bench.sample(other, 103), other, now=103)
            self.assertEqual(decision.state, Use.ACTIONABLE)
            self.assertEqual(self.shown(decision), (self.receipt.briefing.digest,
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
                decision = replaced(self.bench(), refresh=True, **records)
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
            decision = replaced(self.bench(), REBUILT, **options)
            self.held_back(decision, state, reason, reads, notice)
        self.assertEqual(replaced(self.bench(), REBUILT, select=True, refresh=True).state,
                         Use.ACTIONABLE)

    def test_stale_evidence_is_rejected_and_names_no_read(self):
        bench = self.bench()
        reader, receipt, before = briefed(bench, served=["measured", "superseded"])
        decision = bench.hand_off(receipt, before, bench.sample(reader, 100), reader, now=100)
        self.held_back(decision, Use.REJECTED, "revision_stale", (), REJECTED)
        self.assertEqual(self.shown(decision)[1], {NOTICE: REJECTED})

        # The reader is unchanged, but the support behind the references moved on.
        bench, reader = self.live, self.reader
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

    def test_a_refresh_cannot_confirm_a_stale_first_capture(self):
        bench, reader = self.live, self.reader
        bench.brief(reader, 96, 110)
        receipt = bench.deliver(reader, 111)
        before, action = bench.sample(reader, 112), bench.sample(reader, 113)
        decision = bench.hand_off(receipt, before, action, reader, now=113)
        self.held_back(decision, Use.REFRESH, "receipt_missing", ("briefing",), INCOMPLETE)
        self.assertEqual(self.shown(decision)[1], {NOTICE: INCOMPLETE})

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
        self.assertIs(receipt.briefing, self.receipt.briefing)
        decision = bench.hand_off(receipt, before, action, other, now=103)
        self.held_back(decision, Use.REJECTED, "approval_changed", (), REJECTED)

    def test_a_refresh_cannot_legitimize_an_approval_made_after_the_delivery(self):
        bench = self.bench()
        bench.approvals = (Approval(7, "measured", 98, 150),)  # The packet arrived at 96.
        first, receipt, before = briefed(bench)
        self.assertEqual((receipt.delivery.at, before.inventory.approvals[0].approved_at),
                         (96, 98))
        decision = bench.hand_off(receipt, before, bench.sample(first, 100), first, now=100)
        self.held_back(decision, Use.REJECTED, "approval_changed", (), REJECTED)
        # A later capture makes the approval look older than the delivery, on the same
        # reader and on a replacement. The first capture of the briefing still says otherwise.
        for reader in (first, bench.start()):
            receipt = bench.deliver(reader, 101)
            self.assertEqual(receipt.briefing.delivery.at, 96)
            before, action = bench.sample(reader, 102), bench.sample(reader, 103)
            alone = compare_use(before, action, receipt=receipt.delivery, now=103,
                                max_age=MAX_AGE)
            self.assertEqual(alone["continuity"], "confirmed")
            decision = bench.hand_off(receipt, before, action, reader, now=103)
            self.held_back(decision, Use.REJECTED, "approval_changed", (), REJECTED)

    def test_a_refresh_cannot_move_the_packet_or_its_scope(self):
        # The saved request is edited to outlive its review, then delivered again.
        bench = self.bench(review_expires=100)
        first, receipt, before = briefed(bench)
        saved = bench.saved
        fields = dict(saved.untrusted)
        scope = dict(json.loads(fields["memory_review"]), expires_at=150)
        fields["memory_review"] = json.dumps(scope)
        first.stop()
        other = bench.start()
        bench.saved = replace(saved, untrusted=tuple(fields.items()))
        receipt, before = bench.deliver(other, 101), bench.sample(other, 102)
        self.assertTrue(receipt.delivery.delivered)
        decision = bench.hand_off(receipt, before, bench.sample(other, 103), other, now=103)
        self.held_back(decision, Use.REJECTED, "packet_changed", (), REJECTED)
        bench.saved = saved
        decision = bench.hand_off(receipt, before, bench.sample(other, 103), other, now=103)
        self.held_back(decision, Use.REJECTED, "review_expired", (), REJECTED)

        # The launcher's target and the replacement agree on a vault nobody reviewed.
        bench, first = self.live, self.reader
        first.stop()
        bench.target = replace(bench.target, vault="team/other")
        other = bench.start(vault="team/other")
        receipt, before = bench.deliver(other, 101), bench.sample(other, 102)
        action = bench.sample(other, 103)
        alone = compare_use(before, action, receipt=receipt.delivery, now=103, max_age=MAX_AGE)
        self.assertEqual(alone["continuity"], "confirmed")
        decision = bench.hand_off(receipt, before, action, other, now=103)
        self.held_back(decision, Use.REJECTED, "binding_changed", (), REJECTED)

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
                self.held_back(decision, state, reason, (), REJECTED)
                self.assertEqual(self.shown(decision)[1], {NOTICE: REJECTED})

    def test_denied_access_shows_the_recipient_nothing(self):
        bench, reader = self.live, self.reader
        asked = reader.asked
        self.assertGreater(asked, 0)
        for authorized, reason in ((False, "access_withdrawn"), (None, "access_unconfirmed")):
            decision = bench.refuse(reader, authorized, now=100)
            self.held_back(decision, Use.WITHHELD, reason)
            self.assertEqual(serialize(decision.request), serialize(bench.original))
            digest, visible = self.shown(decision)
            self.assertEqual(visible, {})
            self.assertNotEqual(digest, self.receipt.briefing.digest)
        # The access boundary also holds while collecting: the reader was sent nothing.
        self.assertEqual(reader.asked, asked)
        reader.stop()  # Any request would fail from here on.
        self.held_back(bench.refuse(reader, False, now=100), Use.WITHHELD, "access_withdrawn")

    def test_a_capture_of_a_third_reader_is_not_about_the_serving_one(self):
        bench, first = self.live, self.reader
        first.stop()
        second = bench.start(identity="agent:other-reader")
        receipt = bench.deliver(second, 101)  # Another identity, on the second connection.
        second.stop()
        third = bench.start()
        before, action = bench.sample(third, 102), bench.sample(third, 103)
        alone = compare_use(before, action, receipt=receipt.delivery, now=103, max_age=MAX_AGE)
        self.assertEqual(alone["action"]["runtime"], "incompatible")
        # The third reader was never asked who it is. That is owed, and nothing is known yet.
        decision = bench.hand_off(receipt, before, action, third, now=103)
        self.held_back(decision, Use.REFRESH, "reader_changed", CAPTURE, INCOMPLETE)
        receipt = bench.deliver(third, 104)
        before, action = bench.sample(third, 105), bench.sample(third, 106)
        self.assertEqual(bench.hand_off(receipt, before, action, third, now=106).state,
                         Use.ACTIONABLE)

    def test_a_result_holds_for_one_handoff(self):
        bench = self.bench()
        reader, receipt, before = briefed(bench, served=["measured", "superseded", "measured"])
        decision = bench.hand_off(receipt, before, bench.sample(reader, 100), reader, now=100)
        self.held_back(decision, Use.REJECTED, "revision_stale", (), REJECTED)
        # Nothing is remembered. Retiring a rejected packet is up to the launcher.
        before, action = bench.sample(reader, 101), bench.sample(reader, 102)
        self.assertEqual(bench.hand_off(receipt, before, action, reader, now=102).state,
                         Use.ACTIONABLE)

    def test_an_edited_packet_carries_no_reference_past_a_refusal(self):
        # The samples were taken while access held. It is withdrawn right before the handoff.
        bench, reader = self.live, self.reader
        action = bench.sample(reader, 100)
        comparison = compare_use(self.before, action, receipt=self.receipt.delivery, now=100,
                                 max_age=MAX_AGE)
        ticket, brief, review = self.saved.untrusted
        text = brief[1]
        for untrusted in (self.saved.untrusted + (("copy", text),),
                          (ticket, ("renamed", text), review),
                          (("ticket", text), brief, review),
                          (ticket, ("note", "see " + text), brief, review)):
            edited = replace(self.saved, untrusted=untrusted)
            for authorized, state, reason, notice in (
                    (False, Use.WITHHELD, "access_withdrawn", None),
                    (None, Use.WITHHELD, "access_unconfirmed", None),
                    (True, Use.REJECTED, "packet_changed", REJECTED)):
                with self.subTest(fields=[label for label, _ in untrusted], reason=reason):
                    decision = consume(edited, original=ORIGINAL, receipt=self.receipt,
                                       comparison=comparison, action=action,
                                       serving=serving(reader, authorized), now=100,
                                       max_age=MAX_AGE)
                    self.held_back(decision, state, reason, (), notice)
                    _, visible = self.shown(decision)
                    self.assertEqual(visible, {NOTICE: notice} if notice else {})
                    self.assertNotIn("handoff", serialize(decision.request).decode())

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
        inputs = dict(original=ORIGINAL, receipt=self.receipt, comparison=self.comparison,
                      action=self.action, serving=serving(self.reader), now=100,
                      max_age=MAX_AGE)
        return consume(saved or self.saved, **{**inputs, **changes})

    def brief(self, **changes):
        """The receipt with other records of the briefing."""
        return replace(self.receipt, briefing=replace(self.receipt.briefing, **changes))

    def captured(self, **changes):
        """The receipt with another latest capture. The briefing keeps the first one."""
        return replace(self.receipt, delivery=replace(self.receipt.delivery, **changes))

    def compared(self, action, now=100, receipt=None, before=None):
        return compare_use(before or self.before, action,
                           receipt=(receipt or self.receipt).delivery, now=now, max_age=MAX_AGE)

    def with_check(self, section, name, value, continuity="broken"):
        comparison = deepcopy(self.comparison)
        comparison[section][name] = value
        return self.decide(comparison=dict(comparison, continuity=continuity))

    def test_baseline_is_actionable(self):
        self.assertEqual(self.comparison["continuity"], "confirmed")
        decision = self.decide()
        self.assertEqual((decision.state, decision.reason, decision.refresh),
                         (Use.ACTIONABLE, "confirmed", ()))
        self.assertIs(decision.request, self.saved)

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
        # Nor does what the earlier reader served, or that the two served differently.
        comparison["preflight"]["served"] = "stale"
        comparison["changes"]["revision"] = "changed"
        self.held_back(self.decide(comparison=comparison), Use.REFRESH, "reader_changed",
                       CAPTURE, INCOMPLETE)
        comparison["preflight"]["data"] = "stale"
        self.assertEqual(self.decide(comparison=comparison).reason, "support_stale")
        # A comparison that was computed with a capture of another connection says nothing
        # about the runtime or the data of this one.
        elsewhere = replace(self.receipt, connection="pipe-9")
        for section in ("preflight", "action"):
            for name, value in (("runtime", "incompatible"), ("runtime", "disabled"),
                                ("data", "stale")):
                comparison = deepcopy(self.comparison)
                comparison[section][name] = value
                decision = self.decide(comparison=dict(comparison, continuity="broken"),
                                       receipt=elsewhere)
                self.held_back(decision, Use.REFRESH, "reader_changed", CAPTURE, INCOMPLETE)
        comparison = deepcopy(self.comparison)
        comparison["action"]["served"] = "stale"  # That is what the serving reader served.
        self.assertEqual(self.decide(comparison=comparison, receipt=elsewhere).reason,
                         "revision_stale")

    def test_a_gap_never_hides_a_failure_next_to_it(self):
        delivery, briefed = self.receipt.delivery, self.receipt.briefing.sample
        other = replace(delivery, attempt="attempt-b")
        repinned = replace(briefed, inventory=replace(
            briefed.inventory, approvals=(Approval(7, "later", 98, 150),)))
        elsewhere = (delivery.scope[0], "team/other", delivery.scope[2])
        unanswered = dict(version=None, identity=None, delivered=False, checksum=None,
                          records=())
        moved = replace(briefed.assignment,
                        target=replace(briefed.assignment.target, vault="team/other"))
        for receipt, reason in (
                (replace(self.brief(digest=None), delivery=other), "binding_changed"),
                (replace(self.brief(sample=None), delivery=other), "binding_changed"),
                (replace(self.brief(delivery=None), delivery=other), "binding_changed"),
                (replace(self.receipt, process=None, delivery=other), "binding_changed"),
                (self.captured(attempt="attempt-b", at=None), "binding_changed"),
                # A capture for another worker or endpoint is not a capture that is missing.
                (self.captured(worker="worker-c"), "binding_changed"),
                (self.captured(endpoint="elsewhere", scope=None), "binding_changed"),
                (replace(self.receipt, connection="pipe-9", delivery=other), "binding_changed"),
                (self.brief(delivery=replace(delivery, worker="worker-c")), "binding_changed"),
                (replace(self.brief(digest="0" * 64), delivery=None), "packet_changed"),
                (self.brief(digest=None, sample=repinned), "approval_changed"),
                (replace(self.brief(digest=None), delivery=replace(
                    delivery, identity="agent:other-reader")), "runtime_incompatible"),
                # A capture without a release still shows whose it is and where it read.
                (self.captured(version=None, identity="agent:other-reader"),
                 "runtime_incompatible"),
                (self.captured(version=None, scope=elsewhere), "runtime_incompatible"),
                (self.captured(at=None, scope=elsewhere), "runtime_incompatible"),
                (self.captured(identity=None, version="1.0.0"), "runtime_incompatible"),
                (self.captured(at=None, version="0.1.0"), "runtime_stale"),
                (self.captured(scope=None, version="0.1.0"), "runtime_stale"),
                # Both checksums are there and differ. That is not a manifest that is missing.
                (self.captured(checksum="sha256:" + "a" * 64), "approval_changed"),
                (self.brief(delivery=replace(delivery, checksum="sha256:" + "a" * 64)),
                 "approval_changed"),
                (self.captured(records=(7, 8)), "approval_changed"),
                # The first delivery of the briefing was itself never in scope.
                (self.brief(delivery=replace(delivery, identity="agent:other-reader")),
                 "runtime_incompatible"),
                (self.brief(delivery=replace(delivery, version="0.1.0")), "runtime_stale"),
                # Without its time the first capture still shows whose it is and who answered.
                (self.brief(delivery=replace(delivery, at=None, worker="worker-c")),
                 "binding_changed"),
                (self.brief(delivery=replace(delivery, at=None, identity="agent:other-reader")),
                 "runtime_incompatible"),
                (self.brief(delivery=replace(delivery, at=None, version="0.1.0")),
                 "runtime_stale"),
                (self.brief(delivery=replace(delivery, at=None, checksum="sha256:" + "a" * 64)),
                 "approval_changed"),
                # A lookup that says memory is behind or off needs no release next to it.
                (self.captured(**unanswered, lookup=Status.STALE), "runtime_stale"),
                (self.captured(**unanswered, lookup=Status.DISABLED), "memory_disabled"),
                (self.brief(delivery=replace(delivery, **unanswered, lookup=Status.STALE)),
                 "runtime_stale"),
                (self.brief(delivery=replace(delivery, **unanswered, at=None,
                                             lookup=Status.DISABLED)), "memory_disabled"),
                # Unreadable pins leave the job, scope and command of the briefing readable.
                (self.brief(sample=replace(briefed, assignment_id="job-b", inventory=replace(
                    briefed.inventory, approvals=()))), "binding_changed"),
                (self.brief(sample=replace(briefed, inventory=None, assignment=moved)),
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
                                self.brief(digest=None), None):
                    with self.subTest(reason=reason):
                        decision = self.decide(comparison=comparison, action=sample,
                                               receipt=receipt)
                        if receipt is None and reason != "command_unsupported":
                            # Nothing of the briefing is left to hold the sample to.
                            self.assertEqual(decision.state, Use.REFRESH)
                            continue
                        self.held_back(decision, Use.REJECTED, reason, (), REJECTED)
        other_image = replace(action, reader=replace(action.reader, image=rebuilt))
        decision = self.decide(comparison=unjoined, action=other_image,
                               serving=replace(serving(self.reader), image=rebuilt))
        self.held_back(decision, Use.REJECTED, "image_unselected", (), REJECTED)

        # A sample that does not name its vault still shows what its reader cannot do,
        # serves or runs, and the briefing does so without a usable first capture.
        nameless = retarget(action, vault="")
        for sample, reason in (
                (replace(nameless, reader=replace(nameless.reader, supported=False)),
                 "command_unsupported"),
                (replace(nameless, served=((7, "superseded"),)), "revision_stale"),
                (replace(nameless, assignment=replace(nameless.assignment, selected=Report(
                    "supported", rebuilt, supported=("reconcile-append",)))),
                 "image_unselected")):
            decision = self.decide(action=sample, comparison=self.compared(sample))
            self.held_back(decision, Use.REJECTED, reason, (), REJECTED)
        for sample, reason in (
                (replace(briefed, reader=replace(briefed.reader, supported=False)),
                 "command_unsupported"),
                (replace(briefed, served=((7, "superseded"),)), "revision_stale"),
                (replace(briefed, reader=replace(briefed.reader, image=rebuilt)),
                 "image_unselected")):
            for first in (None, replace(delivery, at=None), replace(delivery, delivered=False),
                          replace(delivery, identity=None)):
                decision = self.decide(receipt=self.brief(sample=sample, delivery=first))
                self.held_back(decision, Use.REJECTED, reason, (), REJECTED)
        # A capture is held to the target of a fresh sample as well, so a briefing that
        # does not name its worker or its identity does not hide another one.
        for names, changes, reason in (
                (dict(worker=""), dict(worker="worker-c"), "binding_changed"),
                (dict(identity=None), dict(identity="agent:other-reader"),
                 "runtime_incompatible"),
                (dict(expected_release=None), dict(version="0.1.0"), "runtime_stale")):
            unnamed = self.brief(sample=retarget(briefed, **names))
            for receipt in (replace(unnamed, delivery=replace(delivery, **changes)),
                            replace(unnamed, briefing=replace(
                                unnamed.briefing, delivery=replace(delivery, **changes)))):
                self.held_back(self.decide(receipt=receipt), Use.REJECTED, reason, (), REJECTED)

    def test_fresh_samples_cannot_move_the_job_or_the_command(self):
        call = Report("supported", self.reader.image, supported=("call",))

        def other_job(sample):
            return replace(sample, assignment_id="job-b")

        def other_command(sample):
            return replace(sample, reader=replace(sample.reader, command="call"),
                           assignment=replace(sample.assignment, command="call", selected=call))

        for move in (other_job, other_command):
            with self.subTest(move=move.__name__):
                # Both samples agree with each other and keep the target of the briefing.
                before, action = move(self.before), move(self.action)
                self.assertEqual(action.assignment.target, self.action.assignment.target)
                comparison = self.compared(action, before=before)
                self.assertEqual(comparison["continuity"], "confirmed")
                decision = self.decide(comparison=comparison, action=action)
                self.held_back(decision, Use.REJECTED, "binding_changed", (), REJECTED)

    def test_a_missing_name_is_a_gap_and_another_name_a_failure(self):
        def unnamed(sample):
            return replace(sample, assignment_id=None)

        for move, state, reason in (
                (unnamed, Use.REFRESH, "unbound_sample"),
                (lambda sample: replace(sample, assignment_id=False), Use.REFRESH,
                 "unbound_sample"),
                (lambda sample: replace(sample, assignment_id=7), Use.REFRESH, "unbound_sample"),
                (lambda sample: retarget(sample, vault=False), Use.REFRESH, "unbound_sample"),
                (lambda sample: retarget(sample, enabled="yes"), Use.REFRESH, "unbound_sample"),
                (lambda sample: retarget(sample, vault=""), Use.REFRESH, "unbound_sample"),
                (lambda sample: retarget(sample, local_executable=7), Use.REFRESH,
                 "unbound_sample"),
                # No local executable is a target of its own, as it is for the comparison.
                (lambda sample: retarget(sample, local_executable=None), Use.REJECTED,
                 "binding_changed"),
                (lambda sample: retarget(sample, vault="team/other"), Use.REJECTED,
                 "binding_changed"),
                (lambda sample: retarget(sample, worker="worker-c"), Use.REJECTED,
                 "binding_changed"),
                (lambda sample: retarget(sample, local_executable="0.1.0"), Use.REJECTED,
                 "binding_changed"),
                (lambda sample: retarget(sample, enabled=False), Use.REJECTED,
                 "binding_changed")):
            # Both new samples agree with each other. Only the briefing can tell.
            before, action = move(self.before), move(self.action)
            decision = self.decide(action=action, comparison=self.compared(action, before=before))
            if state is Use.REFRESH:
                self.held_back(decision, state, reason, SAMPLE, INCOMPLETE)
            else:
                self.held_back(decision, state, reason, (), REJECTED)
        # A briefing that does not name its job is a gap in that record.
        decision = self.decide(receipt=self.brief(sample=unnamed(self.before)))
        self.held_back(decision, Use.REFRESH, "receipt_missing", ("briefing",), INCOMPLETE)
        # A capture field that cannot be read is not another worker, endpoint, attempt,
        # identity, vault or release. The existing report would take some of these for one.
        elsewhere = self.receipt.delivery.scope[:2]
        for labels in (dict(worker=False), dict(endpoint=None), dict(attempt=7),
                       dict(worker=" "), dict(identity=7), dict(identity=object()),
                       dict(scope=elsewhere), dict(scope=elsewhere + (3,)), dict(scope="x"),
                       dict(version="0.2"), dict(version="v0.2.0"), dict(version=2),
                       dict(lookup="ok"), dict(delivered="yes"), dict(delivered=1),
                       dict(records=[7]), dict(records=(7, 7)), dict(records=(0,)),
                       # It says that it delivered, but not after which lookup or what.
                       dict(lookup=Status.NO_HITS), dict(lookup=Status.TIMEOUT),
                       dict(lookup=None), dict(checksum=None), dict(records=())):
            self.held_back(self.decide(receipt=self.captured(**labels)), Use.REFRESH,
                           "receipt_unconfirmed", CAPTURE, INCOMPLETE)
            decision = self.decide(receipt=self.brief(
                delivery=replace(self.receipt.delivery, **labels)))
            self.held_back(decision, Use.REFRESH, "receipt_missing", ("briefing",), INCOMPLETE)

    def test_equal_unreadable_bindings_leave_both_samples_incomplete(self):
        for names, reads in ((dict(local_executable=7), ("briefing",) + SAMPLE),
                             (dict(enabled="yes"), READS)):
            with self.subTest(names=names):
                before, action = retarget(self.before, **names), retarget(self.action, **names)
                receipt = self.brief(sample=before)
                # Even a kept confirmation cannot supply the missing binding.
                for comparison in (self.comparison, self.compared(action, before=before)):
                    decision = self.decide(receipt=receipt, action=action, comparison=comparison)
                    self.held_back(decision, Use.REFRESH, "receipt_missing", reads, INCOMPLETE)

    def test_an_unreadable_name_in_either_sample_is_not_a_change(self):
        action = retarget(self.action, local_executable=7)
        comparison = self.compared(action)
        self.assertEqual(comparison["reason"], "binding_changed")
        decision = self.decide(action=action, comparison=comparison)
        self.held_back(decision, Use.REFRESH, "unbound_sample", SAMPLE, INCOMPLETE)
        before = retarget(self.before, local_executable=7)
        decision = self.decide(receipt=self.brief(sample=before),
                               comparison=self.compared(self.action, before=before))
        self.held_back(decision, Use.REFRESH, "receipt_missing", ("briefing",), INCOMPLETE)

    def test_a_stale_revision_needs_an_identifiable_reader(self):
        stale = ((7, "superseded"),)
        blind = replace(self.action, reader=replace(self.action.reader, image=None),
                        served=stale)
        decision = self.decide(action=blind, serving=replace(serving(self.reader), image=None),
                               comparison=self.compared(blind))
        self.held_back(decision, Use.REFRESH, "image_unknown", ("image",), INCOMPLETE)
        self.assertEqual(self.shown(decision)[1], {NOTICE: INCOMPLETE})

    def test_an_unnamed_briefing_reader_cannot_report_a_stale_revision(self):
        blind = replace(self.before.reader, image=None)
        for missing in (dict(process=None, connection=None), dict(process=None),
                        dict(connection=None), dict(reader=blind)):
            with self.subTest(missing=missing):
                before = replace(self.before, served=((7, "superseded"),), **missing)
                decision = self.decide(receipt=self.brief(sample=before))
                self.held_back(decision, Use.REFRESH, "receipt_missing", ("briefing",),
                               INCOMPLETE)
                self.assertEqual(self.shown(decision)[1], {NOTICE: INCOMPLETE})

    def test_comparison_cannot_attribute_an_unnamed_preflight_revision(self):
        before = replace(self.before, served=((7, "superseded"),), process=None)
        decision = self.decide(receipt=self.brief(sample=before),
                               comparison=self.compared(self.action, before=before))
        self.held_back(decision, Use.REFRESH, "receipt_missing",
                       ("briefing", "session", "revision"), INCOMPLETE)

    def test_a_missing_capture_cannot_hide_withdrawn_briefing_support(self):
        inventory = replace(self.before.inventory, revisions=(
            Revision(7, "measured", "withdrawn"),))
        receipt = self.brief(delivery=None, sample=replace(self.before, inventory=inventory))
        self.held_back(self.decide(receipt=receipt), Use.REJECTED, "support_stale", (),
                       REJECTED)

    def test_unhashable_record_ids_are_gaps_in_either_capture(self):
        malformed = self.captured(records=([7],))
        for receipt, reason, reads in (
                (malformed, "receipt_unconfirmed", CAPTURE),
                (self.brief(delivery=malformed.delivery), "receipt_missing", ("briefing",))):
            with self.subTest(reason=reason):
                self.held_back(self.decide(receipt=receipt), Use.REFRESH, reason, reads,
                               INCOMPLETE)

    def test_launcher_handles_a_capture_with_a_numeric_version(self):
        decision = self.live.hand_off(self.captured(version=2), self.before, self.action,
                                      self.reader, now=100)
        self.held_back(decision, Use.REFRESH, "receipt_unconfirmed", CAPTURE, INCOMPLETE)

    def test_the_briefing_must_itself_be_a_confirmed_observation(self):
        delivery, briefed = self.receipt.delivery, self.receipt.briefing.sample
        inventory, target = briefed.inventory, briefed.assignment.target
        other = replace(target, vault="team/other")
        gaps = (
            # It does not say which reader it sampled.
            replace(briefed, process=None), replace(briefed, connection=" "),
            # The inventory, or the reader, of the briefing belongs to another target.
            replace(briefed, inventory=replace(inventory, target=other)),
            replace(briefed, reader=replace(briefed.reader, target=other)),
            replace(briefed, reader=replace(briefed.reader, command="call")),
            # The inventory is of another second than the sample.
            replace(briefed, inventory=replace(inventory, observed_at=98)),
            replace(briefed, inventory=replace(inventory, revisions=None)),
            replace(briefed, served=None),
            replace(briefed, reader=replace(briefed.reader, image=None)),
            replace(briefed, reader=replace(briefed.reader, supported=None)),
            replace(briefed, assignment=replace(briefed.assignment, selected=None)))
        firsts = (
            # The first capture does not say which note version and records it delivered.
            replace(delivery, checksum=None, records=()),
            replace(delivery, checksum=None),
            replace(delivery, records=()),
            replace(delivery, scope=None),
            replace(delivery, identity=None),
            replace(delivery, lookup=None),
            replace(delivery, lookup=Status.NO_HITS, delivered=False),
            replace(delivery, lookup=Status.TIMEOUT, delivered=False))
        # The latest capture and both new samples are valid and agree with each other.
        late = self.captured(at=97)
        for receipt in ([self.brief(sample=sample) for sample in gaps]
                        + [self.brief(delivery=first) for first in firsts]
                        + [replace(late, briefing=replace(late.briefing, delivery=first))
                           for first in firsts]):
            comparison = self.compared(self.action, receipt=receipt)
            self.assertEqual(comparison["continuity"], "confirmed")
            decision = self.decide(receipt=receipt, comparison=comparison)
            self.held_back(decision, Use.REFRESH, "receipt_missing", ("briefing",), INCOMPLETE)
        # What the briefing shows to be wrong is a failure, as it would be at a handoff.
        rebuilt = replace(self.reader.image, sha256="c" * 64)
        for sample, reason in (
                (replace(briefed, served=((7, "superseded"),)), "revision_stale"),
                (replace(briefed, reader=replace(briefed.reader, supported=False)),
                 "command_unsupported"),
                (replace(briefed, reader=replace(briefed.reader, image=rebuilt)),
                 "image_unselected"),
                (replace(briefed, inventory=replace(
                    inventory, revisions=(Revision(7, "measured", "withdrawn"),))),
                 "support_stale")):
            self.held_back(self.decide(receipt=self.brief(sample=sample)), Use.REJECTED, reason,
                           (), REJECTED)

    def test_a_pinned_approval_runs_out_without_any_inventory(self):
        bench = self.bench()
        bench.approvals = (replace(bench.approvals[0], expires_at=105),)
        reader, receipt, before = briefed(bench)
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

    def test_an_expired_sample_is_no_evidence_either_way(self):
        action, inventory = self.action, self.action.inventory
        late = self.captured(at=105)  # Captured again, so only the sample of 100 is old.
        for sample in (
                replace(action, served=((7, "superseded"),)),
                replace(action, reader=replace(action.reader, supported=False)),
                replace(action, assignment_id="job-b"),
                replace(action, inventory=replace(
                    inventory, revisions=(Revision(7, "measured", "withdrawn"),))),
                replace(action, inventory=replace(
                    inventory, approvals=(Approval(7, "later", 98, 150),)))):
            fresh = self.decide(action=sample, comparison=self.compared(sample))
            self.assertEqual(fresh.state, Use.REJECTED)
            for receipt, reads in ((late, SAMPLE), (self.receipt, SAMPLE + CAPTURE)):
                decision = self.decide(action=sample, receipt=receipt, now=111,
                                       comparison=self.compared(sample, 111, receipt))
                self.held_back(decision, Use.REFRESH, "comparison_expired", reads, INCOMPLETE)
        # The same holds for a sample from before the briefing or from a later second.
        for at in (98, 101):
            sample = replace(action, served=((7, "superseded"),),
                             reader=replace(action.reader, observed_at=at))
            self.held_back(self.decide(action=sample), Use.REFRESH, "comparison_expired",
                           SAMPLE, INCOMPLETE)
        # A fresh sample of another reader says nothing about the one that answers now. The
        # support inventory in it does not depend on the reader.
        elsewhere = dict(process="launch-9", connection="pipe-9")
        sample = replace(action, served=((7, "superseded"),), **elsewhere)
        self.held_back(self.decide(action=sample), Use.REFRESH, "comparison_unbound", SAMPLE,
                       INCOMPLETE)
        sample = replace(action, **elsewhere, inventory=replace(
            inventory, revisions=(Revision(7, "measured", "withdrawn"),)))
        self.held_back(self.decide(action=sample), Use.REJECTED, "support_stale", (), REJECTED)
        # What the briefing fixed runs out whatever the samples are.
        decision = self.decide(action=action, receipt=late, now=150,
                               comparison=self.compared(action, 150, late))
        self.held_back(decision, Use.REJECTED, "review_expired", (), REJECTED)
        approval = replace(inventory.approvals[0], expires_at=120)
        sooner = self.brief(sample=replace(self.before, inventory=replace(
            self.before.inventory, approvals=(approval,))))
        self.held_back(self.decide(receipt=sooner, now=120), Use.REJECTED, "support_stale", (),
                       REJECTED)

    def test_unreadable_approvals_are_missing_and_not_changed(self):
        inventory = self.action.inventory
        approval, = inventory.approvals
        for change in (dict(checksum=""), dict(checksum=None), dict(approvals=()),
                       dict(approvals=None), dict(approvals=[approval]),
                       dict(approvals=(replace(approval, revision=""),)),
                       dict(approvals=(approval, "unreadable")), dict(revisions=None),
                       dict(revisions=(Revision(7, "", "verified"),)),
                       dict(revisions=(Revision(7, "measured", "verified"),
                                       Revision(7, "later", "verified")))):
            with self.subTest(change=sorted(change)):
                action = replace(self.action, inventory=replace(inventory, **change))
                decision = self.decide(action=action, comparison=self.compared(action))
                self.held_back(decision, Use.REFRESH, "revision_unknown", ("revision",),
                               INCOMPLETE)
        # The same gaps in the record of the briefing are a gap in that record.
        briefed = self.receipt.briefing.sample
        for change in (dict(checksum=""), dict(approvals=()),
                       dict(approvals=(replace(approval, expires_at=None),))):
            receipt = self.brief(sample=replace(briefed, inventory=replace(
                briefed.inventory, **change)))
            self.held_back(self.decide(receipt=receipt), Use.REFRESH, "receipt_missing",
                           ("briefing",), INCOMPLETE)

    def test_unknown_image_stays_apart_from_withdrawn_access(self):
        blind = replace(self.action, reader=replace(self.action.reader, image=None))
        comparison = self.compared(blind)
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
        refused = replace(serving(self.reader), authorized=False)
        # The record of the briefing is as private as a sample taken now.
        briefed = self.receipt.briefing.sample
        closed = replace(briefed, inventory=replace(briefed.inventory, authorized=False))
        unsure = replace(briefed, inventory=replace(briefed.inventory, authorized=None))
        barred = replace(briefed, assignment=replace(briefed.assignment, authorized=False))
        unasked = replace(briefed, assignment=replace(briefed.assignment, authorized=None))
        for changes, reason in (
                (dict(action=replace(self.action, assignment=denied)), "access_withdrawn"),
                (dict(action=replace(self.action, inventory=unknown)), "access_unconfirmed"),
                (dict(action=WITHHELD), "access_unconfirmed"),
                (dict(comparison=WITHHELD), "access_unconfirmed"),
                (dict(comparison=withheld), "access_unconfirmed"),
                (dict(comparison=withheld, action=WITHHELD), "access_unconfirmed"),
                (dict(serving=None), "access_unconfirmed"),
                (dict(serving=refused, action=WITHHELD), "access_withdrawn"),
                (dict(serving=refused, receipt=None), "access_withdrawn"),
                (dict(receipt=self.brief(sample=closed)), "access_withdrawn"),
                (dict(receipt=self.brief(sample=barred)), "access_withdrawn"),
                (dict(receipt=self.brief(sample=unsure)), "access_unconfirmed"),
                (dict(receipt=self.brief(sample=unasked)), "access_unconfirmed"),
                # Samples that are fresh and authorized do not open a briefing that is not.
                (dict(receipt=self.brief(sample=WITHHELD)), "access_unconfirmed"),
                (dict(receipt=self.brief(delivery=WITHHELD)), "access_unconfirmed"),
                (dict(receipt=replace(self.receipt, briefing=WITHHELD)), "access_unconfirmed"),
                (dict(receipt=replace(self.receipt, delivery=WITHHELD)), "access_unconfirmed"),
                (dict(receipt=WITHHELD), "access_unconfirmed"),
                # A reader that refused the lookup of a capture withdrew access as plainly.
                (dict(receipt=self.captured(lookup=Status.DENIED, delivered=False)),
                 "access_withdrawn"),
                (dict(receipt=self.brief(delivery=replace(
                    self.receipt.delivery, lookup=Status.DENIED))), "access_withdrawn"),
                (dict(receipt=replace(self.captured(lookup=Status.DENIED), connection="pipe-9"),
                      now=150), "access_withdrawn"),
                (dict(receipt=self.brief(sample=closed), action=None, comparison=None),
                 "access_withdrawn")):
            for saved in (self.saved, replace(self.saved, id="other")):
                with self.subTest(changes=sorted(changes), reason=reason):
                    decision = self.decide(saved=saved, **changes)
                    self.held_back(decision, Use.WITHHELD, reason)
                    self.assertEqual(dict(decision.request.untrusted), dict(ticket=TICKET))

    def test_missing_inputs_name_the_reads_to_repeat(self):
        delivery, briefed = self.receipt.delivery, self.receipt.briefing.sample
        unjoined = compare_use(self.before, None, receipt=delivery, now=100, max_age=MAX_AGE)
        self.assertEqual(unjoined, dict(continuity="unknown", reason="missing_sample"))
        late = replace(self.action, reader=replace(self.action.reader, observed_at=89))
        early = replace(briefed, reader=replace(briefed.reader, observed_at=95))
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
                (dict(receipt=delivery), "receipt_missing", ("briefing",) + CAPTURE),
                (dict(receipt=replace(self.receipt, briefing=None)), "receipt_missing",
                 ("briefing",)),
                (dict(receipt=replace(self.receipt, delivery=None)), "receipt_missing", CAPTURE),
                (dict(receipt=replace(self.receipt, delivery=object())), "receipt_missing",
                 CAPTURE),
                (dict(receipt=self.brief(digest=None)), "receipt_missing", ("briefing",)),
                (dict(receipt=self.brief(digest="A" * 64)), "receipt_missing", ("briefing",)),
                (dict(receipt=self.brief(sample=None)), "receipt_missing", ("briefing",)),
                (dict(receipt=self.brief(sample=replace(briefed, inventory=None))),
                 "receipt_missing", ("briefing",)),
                # The briefing needs its first capture, a confirmed one, and a sample after it.
                (dict(receipt=self.brief(delivery=None)), "receipt_missing", ("briefing",)),
                (dict(receipt=self.brief(delivery=replace(delivery, at=None))),
                 "receipt_missing", ("briefing",)),
                (dict(receipt=self.brief(delivery=replace(delivery, delivered=False))),
                 "receipt_missing", ("briefing",)),
                (dict(receipt=self.brief(delivery=replace(delivery, version=None))),
                 "receipt_missing", ("briefing",)),
                (dict(receipt=self.brief(sample=early)), "receipt_missing", ("briefing",)),
                (dict(receipt=replace(self.receipt, connection="pipe-9")), "reader_changed",
                 CAPTURE),
                (dict(receipt=self.captured(at=100)), "comparison_unbound", SAMPLE),
                (dict(receipt=self.captured(at=101)), "receipt_unconfirmed", CAPTURE),
                (dict(receipt=self.captured(at=95)), "receipt_unconfirmed", CAPTURE),
                (dict(receipt=self.captured(delivered=False)), "receipt_unconfirmed", CAPTURE),
                # A lookup that found nothing or did not finish confirms no delivery.
                (dict(receipt=self.captured(lookup=Status.NO_HITS, delivered=False,
                                            checksum=None, records=())),
                 "receipt_unconfirmed", CAPTURE),
                (dict(receipt=self.captured(lookup=Status.TIMEOUT, delivered=False,
                                            checksum=None, records=())),
                 "receipt_unconfirmed", CAPTURE),
                (dict(receipt=self.captured(lookup=None, delivered=False)),
                 "receipt_unconfirmed", CAPTURE),
                (dict(receipt=self.captured(version=None)), "receipt_unconfirmed", CAPTURE),
                (dict(action=replace(self.action, inventory=None)), "revision_unknown",
                 ("revision",))):
            with self.subTest(reason=reason, changes=sorted(changes)):
                self.held_back(self.decide(**changes), Use.REFRESH, reason, reads, INCOMPLETE)

    def test_an_old_receipt_is_a_gap_and_an_old_release_a_failure(self):
        bench, reader = self.live, self.reader
        before, action = bench.sample(reader, 110), bench.sample(reader, 111)
        decision = bench.hand_off(self.receipt, before, action, reader, now=111)
        self.held_back(decision, Use.REFRESH, "receipt_expired", CAPTURE, INCOMPLETE)
        for changes, reason in ((dict(version="0.1.0"), "runtime_stale"),
                                (dict(version="1.0.0"), "runtime_incompatible"),
                                (dict(identity="agent:other"), "runtime_incompatible"),
                                (dict(attempt="attempt-b"), "binding_changed")):
            receipt = self.captured(**changes)
            self.held_back(self.decide(receipt=receipt), Use.REJECTED, reason, (), REJECTED)
            # A process keeps its release and identity, so the age of the capture does not
            # turn what it showed of them into a gap.
            decision = bench.hand_off(receipt, before, action, reader, now=111)
            self.held_back(decision, Use.REJECTED, reason, (), REJECTED)
        # What it saw of the note and of the lookup belongs to its second and is not read
        # once it is old.
        for changes, reason in ((dict(checksum="sha256:" + "a" * 64), "approval_changed"),
                                (dict(lookup=Status.STALE), "runtime_stale"),
                                (dict(lookup=Status.DISABLED), "memory_disabled")):
            receipt = self.captured(**changes)
            self.held_back(self.decide(receipt=receipt), Use.REJECTED, reason, (), REJECTED)
            decision = bench.hand_off(receipt, before, action, reader, now=111)
            self.held_back(decision, Use.REFRESH, "receipt_expired", CAPTURE, INCOMPLETE)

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
            decision = consume(bench.saved, original=ORIGINAL, receipt=receipt,
                               comparison=comparison, action=action, serving=serving(reader),
                               now=now, max_age=MAX_AGE)
            self.assertEqual((decision.state, decision.reason), (state, reason))

    def test_the_receipt_covers_exactly_the_saved_packet(self):
        saved = self.saved
        ticket, brief, review = saved.untrusted
        text = brief[1]
        scope = json.loads(review[1])

        def reviewed(**changes):
            return "memory_review", json.dumps(dict(scope, **changes))

        # With the digest of the briefing every edit is a changed packet. Without it, the
        # packet still has to be the original with the two fields of a reviewed brief.
        gap = (Use.REFRESH, "receipt_missing")
        for untrusted, reason in (
                ((ticket, ("memory_brief", text.replace("64", "65")), review), None),
                ((ticket, brief, reviewed(expires_at=900)), None),
                ((ticket, brief, reviewed(expires_at=100)), "review_expired"),
                ((ticket, brief, reviewed(repository="a/b")), "binding_changed"),
                (saved.untrusted + (("note", "added later"),), "packet_unsupported"),
                ((("ticket", "Another ticket."), brief, review), "packet_unsupported"),
                ((ticket, review, brief), "packet_unsupported"),
                ((brief, review), "packet_unsupported"),
                ((ticket,), "packet_unsupported"),
                ((ticket, brief), "packet_unsupported"),
                ((ticket, review), "packet_unsupported"),
                ((ticket, brief, ("memory_review", "{")), "packet_unsupported"),
                ((ticket, brief, ("memory_review", "[]")), "packet_unsupported"),
                ((ticket, brief, reviewed(expires_at="150")), "packet_unsupported"),
                ((ticket, brief, reviewed(extra=1)), "packet_unsupported"),
                ((ticket, ("evidence_references", text)), "packet_unsupported"),
                (saved.untrusted + (("evidence_references", text),), "packet_unsupported")):
            with self.subTest(reason=reason, fields=[label for label, _ in untrusted]):
                edited = replace(saved, untrusted=untrusted)
                self.held_back(self.decide(saved=edited), Use.REJECTED, "packet_changed", (),
                               REJECTED)
                decision = self.decide(saved=edited, receipt=self.brief(digest=None))
                self.assertEqual((decision.state, decision.reason),
                                 (Use.REJECTED, reason) if reason else gap)
                # A digest of the edited bytes does not make another kind of packet usable.
                pinned = self.brief(digest=sha256(serialize(edited)).hexdigest())
                if reason:
                    self.held_back(self.decide(saved=edited, receipt=pinned), Use.REJECTED,
                                   reason, (), REJECTED)
        for edited in (replace(saved, id="attempt-b"), replace(saved, instructions="Do more."),
                       replace(saved, untrusted=saved.untrusted + (("blob", object()),))):
            self.held_back(self.decide(saved=edited), Use.REJECTED, "packet_changed", (),
                           REJECTED)
            decision = self.decide(saved=edited, receipt=self.brief(digest=None))
            self.held_back(decision, Use.REJECTED, "packet_unsupported", (), REJECTED)
        # What a held-back handoff returned is not the saved request of the next one.
        again = self.decide(saved=self.decide(comparison=None).request)
        self.held_back(again, Use.REJECTED, "packet_changed", (), REJECTED)
        # The notice is the only thing a held-back request can add.
        bare = len(serialize(ORIGINAL))
        self.assertEqual(len(serialize(again.request)) - bare, 41)
        self.assertEqual(len(serialize(self.decide(comparison=None).request)) - bare, 43)

    def test_nothing_private_reaches_a_log(self):
        private = ("attempt-a", "job-a", self.reader.process, self.reader.connection,
                   self.reader.image.sha256, "measured", self.receipt.briefing.digest,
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
        for item in (self.receipt, self.receipt.briefing, serving(self.reader)):
            for value in (self.reader.process, self.receipt.briefing.digest, "job-a"):
                self.assertNotIn(value, repr(item))

    def test_arguments(self):
        ticket, brief, review = self.saved.untrusted
        for changes in (dict(now=True), dict(now=-1), dict(max_age=1.5), dict(max_age=None),
                        dict(saved=serialize(self.saved)), dict(original=None),
                        dict(original=serialize(ORIGINAL)),
                        # The original is the assignment from before the references.
                        dict(original=self.saved),
                        dict(original=replace(ORIGINAL, untrusted=(ticket, brief))),
                        dict(original=replace(ORIGINAL, untrusted=(ticket, review))),
                        dict(original=replace(ORIGINAL, untrusted=(
                            ticket, ("evidence_references", "{}")))),
                        dict(original=self.decide(comparison=None).request)):
            with self.assertRaises(ValueError):
                self.decide(**changes)
        self.assertEqual(self.decide(max_age=0).reason, "receipt_expired")


if __name__ == "__main__":
    unittest.main()
