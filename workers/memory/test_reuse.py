"""Handoff checks against disposable readers and recipients that share one version."""
import io
import json
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

from integrations.exograph.runtime_status.continuity import WITHHELD, compare_use
from integrations.exograph.runtime_status.evidence import Revision
from workers.assignment_evidence import serialize
from workers.assignment_evidence.briefing import INCOMPLETE
from workers.memory.reuse import NOTICE, READS, REJECTED, Decision, Receipt, Serving, Use, consume
from workers.memory.reuse_demo import (
    MAX_AGE, READER, REBUILT, Bench, briefed, main, recipient, replaced)

CAPTURE = ("identity", "scope", "revision")
SAMPLE = ("session", "image", "revision")


def serving(reader, authorized=True):
    return Serving(authorized, reader.process, reader.connection, reader.image)


class Case(unittest.TestCase):
    def shown(self, decision):
        """Send the decision's request to a fresh recipient and return what it saw."""
        digest, visible = recipient(decision.request)
        self.assertEqual(visible.get("ticket"), "Export B as agreed.")
        return digest, visible

    def held_back(self, decision, state, reason, reads=(), notice=None):
        self.assertEqual((decision.state, decision.reason, decision.refresh),
                         (state, reason, tuple(reads)))
        self.assertEqual(decision.text, "")
        labels = dict(decision.request.untrusted)
        self.assertNotIn("memory_brief", labels)
        self.assertEqual(labels.get(NOTICE), notice)
        self.assertEqual(replace(decision.request, untrusted=()),
                         replace(self.bench.saved, untrusted=()))


class DisposableTests(Case):
    def setUp(self):
        self.bench, self.reader, self.receipt, self.before = briefed()

    def test_unchanged_reader_returns_the_saved_packet(self):
        decision = self.bench.hand_off(self.receipt, self.before,
                                       self.bench.sample(self.reader, 1, 100), self.reader, now=100)
        self.assertEqual(decision.summary(), dict(state="actionable", reason="confirmed",
                                                  refresh=[]))
        self.assertIs(decision.request, self.bench.saved)
        self.assertEqual(decision.text, self.bench.brief.text)
        digest, visible = self.shown(decision)
        self.assertEqual(digest, self.receipt.digest)
        self.assertEqual(visible, dict(ticket="Export B as agreed.",
                                       memory_brief=self.bench.brief.text))
        self.assertEqual(json.loads(visible["memory_brief"])["source"], "handoff:8")

    def test_same_version_replacement_inherits_no_clearance(self):
        bench, first = self.bench, self.reader
        cleared = bench.sample(first, 1, 100)
        kept = compare_use(self.before, cleared, receipt=self.receipt.delivery, now=100,
                           max_age=MAX_AGE)
        self.assertEqual(kept["continuity"], "confirmed")
        for source, same_image in ((READER, True), (REBUILT, False)):
            other = bench.start(source)
            bench.selected = other.image  # The launcher now selects the build that is attached.
            self.assertEqual(other.answers[0][0], self.receipt.delivery.version)
            self.assertEqual(other.image == first.image, same_image)

            # The comparison that cleared the first reader says nothing about this one.
            decision = consume(bench.saved, receipt=self.receipt, comparison=kept, action=cleared,
                               serving=serving(other), now=100, max_age=MAX_AGE)
            self.held_back(decision, Use.REFRESH, "comparison_unbound",
                           ("session", "image") + CAPTURE, INCOMPLETE)

            # A fresh comparison sees the switch. The old receipt was shown to the old reader.
            decision = bench.hand_off(self.receipt, self.before, bench.sample(other, 0, 100),
                                      other, now=100)
            self.held_back(decision, Use.REFRESH, "reader_changed", CAPTURE, INCOMPLETE)
            self.assertEqual(self.shown(decision)[1],
                             {"ticket": "Export B as agreed.", NOTICE: INCOMPLETE})

            # Two samples on the new pipe agree with each other, and the old receipt still
            # looks current. The comparison alone would clear it.
            before, action = bench.sample(other, 0, 99), bench.sample(other, 1, 100)
            alone = compare_use(before, action, receipt=self.receipt.delivery, now=100,
                                max_age=MAX_AGE)
            self.assertEqual(alone["continuity"], "confirmed")
            decision = bench.hand_off(self.receipt, before, action, other, now=100)
            self.held_back(decision, Use.REFRESH, "reader_changed", CAPTURE, INCOMPLETE)
            # Relabelling the receipt is a launcher error this cannot see. Leaving it unknown
            # is caught.
            unbound = replace(self.receipt, process=None)
            decision = bench.hand_off(unbound, before, action, other, now=100)
            self.held_back(decision, Use.REFRESH, "receipt_unbound", CAPTURE, INCOMPLETE)

            # Scope, identity and revisions read again on the new connection clear it.
            receipt, before = bench.deliver(other, 101), bench.sample(other, 0, 102)
            decision = bench.hand_off(receipt, before, bench.sample(other, 1, 103), other, now=103)
            self.assertEqual(decision.state, Use.ACTIONABLE)
            self.assertEqual(self.shown(decision)[1]["memory_brief"], bench.brief.text)
            # That clearance in turn does not reach back to the first reader.
            decision = bench.hand_off(receipt, before, bench.sample(other, 1, 103), first, now=103)
            self.assertEqual(decision.reason, "comparison_unbound")

    def test_reconnecting_to_a_build_nobody_selected_is_a_negative_result(self):
        self.held_back(replaced(REBUILT), Use.REJECTED, "image_unselected", (), REJECTED)
        self.held_back(replaced(REBUILT, select=True), Use.REFRESH, "reader_changed", CAPTURE,
                       INCOMPLETE)
        self.assertEqual(replaced(REBUILT, select=True, refresh=True).state, Use.ACTIONABLE)

    def test_stale_evidence_is_rejected_and_names_no_read(self):
        bench, reader, receipt, before = briefed("--drift")
        decision = bench.hand_off(receipt, before, bench.sample(reader, 1, 100), reader, now=100)
        self.held_back(decision, Use.REJECTED, "revision_stale", (), REJECTED)
        self.assertEqual(self.shown(decision)[1],
                         {"ticket": "Export B as agreed.", NOTICE: REJECTED})

        # The reader is unchanged, but the support behind the references moved on.
        bench, reader = self.bench, self.reader
        approval, = bench.approvals
        for heads, approvals, reason in (
                ((Revision(8, "later", "verified"),), bench.approvals, "support_stale"),
                ((Revision(8, "corrected", "withdrawn"),), bench.approvals, "support_stale"),
                (bench.heads, (replace(approval, approved_at=95),), "approval_changed")):
            bench.heads, bench.approvals = heads, approvals
            decision = bench.hand_off(self.receipt, self.before, bench.sample(reader, 1, 100),
                                      reader, now=100)
            self.held_back(decision, Use.REJECTED, reason, (), REJECTED)
        bench.heads, bench.approvals = (Revision(8, "corrected", "verified"),), (approval,)
        before, action = bench.sample(reader, 0, 104), bench.sample(reader, 1, 105)
        self.assertEqual(bench.hand_off(self.receipt, before, action, reader, now=105).state,
                         Use.ACTIONABLE)
        bench.approvals = (replace(approval, expires_at=105),)  # Expiry is exclusive.
        before, action = bench.sample(reader, 0, 104), bench.sample(reader, 1, 105)
        decision = bench.hand_off(self.receipt, before, action, reader, now=105)
        self.held_back(decision, Use.REJECTED, "support_stale", (), REJECTED)

    def test_denied_access_shows_the_recipient_nothing(self):
        bench, reader = self.bench, self.reader
        action = bench.sample(reader, 1, 100)
        original = replace(bench.saved, untrusted=(("ticket", "Export B as agreed."),))
        for authorized, reason in ((False, "access_withdrawn"), (None, "access_unconfirmed")):
            decision = bench.hand_off(self.receipt, self.before, action, reader, now=100,
                                      authorized=authorized)
            self.held_back(decision, Use.WITHHELD, reason)
            self.assertEqual(serialize(decision.request), serialize(original))
            digest, visible = self.shown(decision)
            self.assertEqual(visible, dict(ticket="Export B as agreed."))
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
            ("newly_selected_build", "refresh", "reader_changed", list(CAPTURE), 0, INCOMPLETE),
            ("unselected_build", "rejected", "image_unselected", [], 0, REJECTED),
            ("stale_evidence", "rejected", "revision_stale", [], 0, REJECTED),
            ("unknown_image", "refresh", "image_unknown", ["image"], 0, INCOMPLETE),
            ("denied", "withheld", "access_withdrawn", [], 0, None)])
        for value in ("attempt-a", "launch-", "pipe-", "handoff:", "corrected", "smoke"):
            self.assertNotIn(value, output.getvalue())
        guide = Path(__file__).with_name("README.md").read_text(encoding="utf-8")
        self.assertIn("```text\n" + output.getvalue() + "```", guide)


class RuleTests(Case):
    """One confirmed handoff, then one input changed at a time."""

    @classmethod
    def setUpClass(cls):
        cls.bench, cls.reader, cls.receipt, cls.before = briefed()
        cls.action = cls.bench.sample(cls.reader, 1, 100)
        cls.comparison = compare_use(cls.before, cls.action, receipt=cls.receipt.delivery,
                                     now=100, max_age=MAX_AGE)

    def decide(self, saved=None, **changes):
        inputs = dict(receipt=self.receipt, comparison=self.comparison, action=self.action,
                      serving=serving(self.reader), now=100, max_age=MAX_AGE)
        return consume(saved or self.bench.saved, **{**inputs, **changes})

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
        self.assertEqual(decision.refresh, tuple(r for r in READS if r in decision.refresh))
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
        wrong = dict(saved=replace(self.bench.saved, id="other"), receipt=None)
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
                self.assertEqual(dict(decision.request.untrusted),
                                 dict(ticket="Export B as agreed."))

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
                (dict(now=111), "comparison_expired", SAMPLE + ("identity", "scope")),
                (dict(now=99), "comparison_expired", SAMPLE),
                (dict(serving=replace(serving(self.reader), process=" ")), "session_unknown",
                 ("session",) + CAPTURE),
                (dict(serving=replace(serving(self.reader), connection="pipe-9")),
                 "comparison_unbound", SAMPLE + ("identity", "scope")),
                (dict(receipt=None), "receipt_missing", ("delivery",) + CAPTURE),
                (dict(receipt=replace(self.receipt, delivery=None)), "receipt_missing",
                 ("delivery",) + CAPTURE),
                (dict(receipt=replace(self.receipt, digest=None)), "receipt_missing",
                 ("delivery",) + CAPTURE),
                (dict(receipt=replace(self.receipt, digest="A" * 64)), "receipt_missing",
                 ("delivery",) + CAPTURE),
                (dict(receipt=replace(self.receipt, connection="pipe-9")), "reader_changed",
                 CAPTURE),
                (dict(receipt=replace(self.receipt, delivery=replace(delivery, at=100))),
                 "comparison_unbound", SAMPLE),
                (dict(receipt=replace(self.receipt, delivery=replace(delivery, delivered=False))),
                 "receipt_unconfirmed", CAPTURE),
                (dict(receipt=replace(self.receipt, delivery=replace(delivery, version=None))),
                 "receipt_unconfirmed", CAPTURE),
                (dict(receipt=replace(self.receipt, delivery=object())), "receipt_missing",
                 ("delivery",) + CAPTURE)):
            with self.subTest(reason=reason, changes=sorted(changes)):
                decision = self.decide(**changes)
                self.held_back(decision, Use.REFRESH, reason,
                               tuple(r for r in READS if r in reads), INCOMPLETE)

    def test_an_old_receipt_is_a_gap_and_an_old_release_a_failure(self):
        bench, reader = self.bench, self.reader
        before, action = bench.sample(reader, 0, 110), bench.sample(reader, 1, 111)
        decision = bench.hand_off(self.receipt, before, action, reader, now=111)
        self.held_back(decision, Use.REFRESH, "receipt_expired", CAPTURE, INCOMPLETE)
        delivery = self.receipt.delivery
        for changes, reason in ((dict(version="0.1.0"), "runtime_stale"),
                                (dict(version="1.0.0"), "runtime_incompatible"),
                                (dict(identity="agent:other"), "runtime_incompatible"),
                                (dict(attempt="attempt-b"), "binding_changed")):
            receipt = replace(self.receipt, delivery=replace(delivery, **changes))
            self.held_back(self.decide(receipt=receipt), Use.REJECTED, reason, (), REJECTED)

    def test_an_approval_that_ran_out_since_the_comparison_is_noticed(self):
        bench = Bench()
        bench.approvals = (replace(bench.approvals[0], expires_at=105),)
        reader = bench.start()
        receipt, before, action = (bench.deliver(reader, 96), bench.sample(reader, 0, 99),
                                   bench.sample(reader, 1, 100))
        comparison = compare_use(before, action, receipt=receipt.delivery, now=100,
                                 max_age=MAX_AGE)
        self.assertEqual(comparison["continuity"], "confirmed")
        for now, state, reason in ((104, Use.ACTIONABLE, "confirmed"),
                                   (105, Use.REJECTED, "support_stale")):
            decision = consume(bench.saved, receipt=receipt, comparison=comparison,
                               action=action, serving=serving(reader), now=now, max_age=MAX_AGE)
            self.assertEqual((decision.state, decision.reason), (state, reason))
        # Without the inventory of the action sample nothing shows the support is current.
        decision = consume(bench.saved, receipt=receipt, comparison=comparison,
                           action=replace(action, inventory=None), serving=serving(reader),
                           now=100, max_age=MAX_AGE)
        self.assertEqual(decision.summary(), dict(state="refresh", reason="revision_unknown",
                                                  refresh=["revision"]))

    def test_the_receipt_covers_exactly_the_saved_packet(self):
        saved = self.bench.saved
        text = self.bench.brief.text
        edited = (("ticket", "Export B as agreed."), ("memory_brief", text.replace("JSON", "CSV")))
        for untrusted, reason in (
                (edited, "packet_changed"),
                (saved.untrusted + (("note", "added later"),), "packet_changed"),
                (saved.untrusted[:1], "packet_unsupported"),
                (saved.untrusted[:1] + (("evidence_references", text),), "packet_unsupported"),
                (saved.untrusted + (("evidence_references", text),), "packet_unsupported")):
            decision = self.decide(saved=replace(saved, untrusted=untrusted))
            self.assertEqual((decision.state, decision.reason), (Use.REJECTED, reason))
            visible = dict(decision.request.untrusted)
            self.assertEqual(visible.pop(NOTICE), REJECTED)
            self.assertNotIn(text, visible.values())
            self.assertLessEqual(set(visible), {"ticket", "note"})
        self.assertEqual(self.decide(saved=replace(saved, id="attempt-b")).reason,
                         "binding_changed")
        unreadable = replace(saved, untrusted=saved.untrusted + (("blob", object()),))
        self.assertEqual(self.decide(saved=unreadable).reason, "packet_changed")
        # A notice from an earlier handoff is replaced, never repeated.
        again = self.decide(saved=self.decide(comparison=None).request)
        self.assertEqual(dict(again.request.untrusted)[NOTICE], REJECTED)

    def test_nothing_private_reaches_a_log(self):
        private = ("attempt-a", "job-a", self.reader.process, self.reader.connection,
                   self.reader.image.sha256, "corrected", self.receipt.digest,
                   self.bench.target.identity, self.bench.brief.text, "handoff:8")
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
                        dict(saved=serialize(self.bench.saved))):
            with self.assertRaises(ValueError):
                self.decide(**changes)
        self.assertEqual(self.decide(max_age=0).reason, "receipt_expired")


if __name__ == "__main__":
    unittest.main()
