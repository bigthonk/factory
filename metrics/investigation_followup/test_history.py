from dataclasses import replace
import json
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from metrics.investigation_followup.followup import History, assess
from metrics.investigation_followup.replay import fixture, history_fixture


class HistoryTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        environment = patch.dict(os.environ, HOME=home.name)
        environment.start()
        self.addCleanup(environment.stop)
        self.data = history_fixture()
        self.history = self.data["history"]
        self.notice = self.history.revisions[0]
        self.support, self.reversal = self.history.reviews

    def report(self, **changes):
        return assess(**dict(self.data, history=replace(self.history, **changes)))

    def test_frozen_counts_and_independent_cutoffs(self):
        # Reconstruct the original report with access at the original tick.
        items = [replace(item, current=replace(item.current, observed_at=120))
                 for item in self.data["investigations"]]
        original = assess(**dict(self.data, history=None, now=120, investigations=items))
        self.assertEqual(original["accepted"], dict(count=3, denominator=3, rate=1))
        self.assertEqual(original["confirmed_change"], dict(count=1, denominator=3, rate=1/3))
        self.assertEqual(original["results_with_change"], dict(count=1, denominator=2, rate=.5))
        for tick, supported, reopened, reversed_count, missing, rate in (
                (120, 0, 0, 0, 3, None), (124, 1, 0, 0, 2, 0),
                (125, 1, 2, 0, 0, 0), (144, 1, 2, 0, 0, 0),
                (145, 1, 1, 1, 0, .5)):
            with self.subTest(tick=tick):
                report = self.report(as_of=tick)
                history = report.pop("history")
                self.assertEqual(report, original)
                resolved = supported + reversed_count
                self.assertEqual(history, dict(
                    status="measured" if resolved else "missing_data",
                    snapshot_at=120, as_of=tick, still_supported=supported,
                    reopened=reopened, reversed=reversed_count, missing_followup=missing,
                    review_coverage=dict(count=resolved, denominator=3, rate=resolved/3),
                    reversal_rate=dict(count=reversed_count, denominator=resolved, rate=rate)))
        # An old view replayed from the full log equals the actual prefix.
        self.assertEqual(self.report(as_of=120), self.report(as_of=120, revisions=(), reviews=()))

    def test_notice_and_verdict_replays_and_input_order(self):
        self.assertEqual(self.report(), self.report(
            revisions=self.history.revisions[::-1] * 2, reviews=self.history.reviews[::-1] * 2))
        supported = replace(self.reversal, action_id="ignored-action", verdict="supported")
        history = self.report(reviews=self.history.reviews + (supported,))["history"]
        self.assertEqual(history["still_supported"], 2)
        self.assertEqual(history["reversed"], 1)
        self.assertEqual(history["reopened"], 0)

    def test_copy_is_inert_and_correction_only_reopens(self):
        copy = replace(self.notice, kind="report_copy")
        history = self.report(revisions=(copy,))["history"]
        self.assertEqual(history["missing_followup"], 3)
        self.assertIsNone(history["reversal_rate"]["rate"])
        for kind in ("correction", "withdrawal", "replication"):
            notice = replace(self.notice, kind=kind)
            history = self.report(revisions=(notice,), reviews=())["history"]
            self.assertEqual(history["reopened"], 2)
            self.assertEqual(history["reversed"], 0)
            self.assertIsNone(history["reversal_rate"]["rate"])

    def test_latest_revision_requires_fresh_review(self):
        decision = replace(self.reversal, recorded_at=130)
        newer = replace(self.notice, revision_id="new", recorded_at=135, kind="correction")
        rows = (newer, self.notice)
        old = self.report(revisions=rows, reviews=(decision,), as_of=134)["history"]
        self.assertEqual(old["reversed"], 1)
        current = self.report(revisions=rows, reviews=(decision, self.reversal))["history"]
        self.assertEqual(current["reopened"], 2)
        self.assertIsNone(current["reversal_rate"]["rate"])
        copy = replace(newer, kind="report_copy")
        self.assertEqual(self.report(revisions=(copy, self.notice), reviews=(decision,))
                         ["history"]["reversed"], 1)

    def test_requires_exact_later_independent_review(self):
        for changes in (dict(action_id="unaffected-action"), dict(result_ref="record-2"),
                        dict(action_id="unknown"), dict(revision_id="stale"), dict(by="Reader"),
                        dict(by="WRITER"), dict(by="Judge"), dict(by="Contributor"),
                        dict(independent=1), dict(independent=False), dict(verdict="unknown"),
                        dict(recorded_at=125), dict(recorded_at=124), dict(recorded_at=146),
                        dict(recorded_at=True)):
            with self.subTest(changes=changes):
                history = self.report(revisions=(replace(self.notice, by="contributor"),),
                                      reviews=(replace(self.reversal, **changes),))["history"]
                self.assertEqual(history["reopened"], 2)
                self.assertEqual(history["missing_followup"], 1)
                self.assertIsNone(history["reversal_rate"]["rate"])
        conflict = replace(self.reversal, verdict="supported")
        for reviews in ((self.reversal, conflict), (conflict, self.reversal)):
            self.assertEqual(self.report(reviews=reviews)["history"]["reopened"], 3)

    def test_only_after_each_acceptance_and_only_original_acceptances(self):
        first, second, third = self.data["acceptances"]
        self.data["acceptances"] = [replace(first, reviewed_at=116), second, third]
        notice = replace(self.notice, recorded_at=116)
        history = self.report(revisions=(notice,))["history"]
        self.assertEqual(history["missing_followup"], 2)
        self.assertEqual(history["reopened"], 1)
        self.assertEqual(history["reversed"], 0)
        self.data["acceptances"] = [replace(first, accepted=False), replace(second, reviewed_at=121)]
        report = self.report()
        self.assertEqual(report["accepted"]["count"], 0)
        self.assertEqual(report["rejected"], 1)
        self.assertIsNone(report["history"]["review_coverage"]["rate"])
        self.assertEqual(report["history"]["missing_followup"], 0)

    def test_all_accepted_including_abstention_and_missing_plan(self):
        data = fixture()
        data["history"] = History("Quill", "reader", "sample/files", "demo", 120, 120, 120,
                                  (replace(self.notice, recorded_at=118),))
        report = assess(**data)
        self.assertEqual(report["accepted"]["count"], 4)
        self.assertEqual(report["history"]["reopened"], 4)
        self.assertEqual(report["comparable"]["count"], 2)

    def test_denied_or_ambiguous_export_withholds_everything(self):
        for changes in (dict(project="other"), dict(recipient="Reader"), dict(repository="other"),
                        dict(vault="other"), dict(readable_at=None), dict(readable_at=120),
                        dict(as_of=146), dict(as_of=119), dict(snapshot_at=True),
                        dict(revisions=(replace(self.notice, result_ref="outside"),)),
                        dict(reviews=(replace(self.reversal, result_ref="outside"),)),
                        dict(revisions=(self.notice, replace(self.notice, recorded_at=126))),
                        dict(revisions=(self.notice, replace(self.notice, revision_id="other")))):
            with self.subTest(changes=changes):
                self.assertEqual(self.report(**changes), {"status": "withheld"})
        item = self.data["investigations"][0]
        for changes in (dict(observed_at=120), dict(expires_at=145), dict(readable=())):
            self.data["investigations"][0] = replace(item, current=replace(item.current, **changes))
            self.assertEqual(self.report(as_of=120), {"status": "withheld"})

    def test_future_revision_content_is_outside_cutoff_but_scope_is_always_checked(self):
        later = replace(self.notice, kind="unknown")
        self.assertEqual(self.report(as_of=120, revisions=(later,)),
                         self.report(as_of=120, revisions=()))
        self.assertEqual(self.report(as_of=125, revisions=(later,)), {"status": "withheld"})
        outside = replace(self.notice, result_ref="outside")
        self.assertEqual(self.report(as_of=120, revisions=(outside,)), {"status": "withheld"})

    def test_output_contains_only_aggregates_and_window(self):
        text = json.dumps(self.report())
        for value in (self.history.project, self.history.vault, self.history.recipient,
                      self.history.repository):
            self.assertNotIn(value, text)
        for notice in self.history.revisions:
            for value in (notice.revision_id, notice.result_ref, notice.by):
                self.assertNotIn(value, text)
        for review in self.history.reviews:
            for value in (review.action_id, review.by):
                self.assertNotIn(value, text)
