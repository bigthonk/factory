import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from integrations.exograph.delivery_receipts import create_spec, report, worker_entry
from integrations.exograph.worker_read.snapshot import note_path
from workers.assignment_evidence import demo, receiver


def render(attempt="first", repository=demo.QUERY.repository, **changes):
    location = replace(demo.DOCUMENT.location, note=note_path(repository))
    args = dict(request=demo.assignment(attempt, 9, "abstain"),
                query=replace(demo.QUERY, repository=repository), vault="demo",
                document=replace(demo.DOCUMENT, location=location), catalog=demo.CATALOG,
                review=replace(demo.REVIEW, repository=repository), now=100, cached_at=95)
    return create_spec(**dict(args, **changes))


def wire(request):
    return json.dumps(asdict(request), default=sorted).encode("ascii")


def observe(request, origin, **changes):
    args = dict(repository=demo.QUERY.repository, vault="demo", issue=request.issue,
                attempt=request.id, received_digest=hashlib.sha256(wire(request)).hexdigest(),
                origin=origin, now=105)
    return worker_entry(**dict(args, **changes))


class Delivery(unittest.TestCase):
    def setUp(self):
        self.prepared, self.selected = render()
        self.request = self.prepared.request

    def check(self, entry, state, age=None, *, max_age=20):
        matches = {"missing": None, "changed": False, "confirmed": True, "stale": True}
        self.assertEqual(report(self.selected, entry, max_age=max_age),
                         dict(state=state, matches=matches[state], cache_age_seconds=age))

    def test_receiver_receipt_independent_of_using_the_note(self):
        for value, cited in (("64", True), ("unknown", False)):
            claim = demo.REVIEW.claim._replace(value=value)
            prepared, selected = render(catalog={"capacity": claim},
                                        review=replace(demo.REVIEW, claim=claim))
            with tempfile.TemporaryDirectory() as home:
                output = subprocess.check_output(
                    [sys.executable, "-I", "-S", str(Path(receiver.__file__).resolve())],
                    input=wire(prepared.request), cwd=home, env={"HOME": home}, timeout=5)
            response = json.loads(output)
            self.assertEqual(response["answer"]["citation"] is not None, cited)
            entry = observe(prepared.request, selected, received_digest=response["receipt"])
            self.assertEqual(report(selected, entry, max_age=20)["state"], "confirmed")

    def test_refresh_cannot_relabel_or_rejuvenate_the_written_spec(self):
        location = replace(demo.DOCUMENT.location, checksum="snapshot3")
        refreshed, newer = render(document=replace(demo.DOCUMENT, location=location),
                                  review=replace(demo.REVIEW, checksum="snapshot3"),
                                  cached_at=103, now=104)
        self.assertEqual(self.request, refreshed.request)
        self.assertNotEqual(self.selected.evidence, newer.evidence)
        original = observe(self.request, self.selected)
        self.check(original, "confirmed", 10)
        self.check(original, "stale", 10, max_age=10)
        self.check(observe(refreshed.request, newer), "changed")
        self.check(observe(self.request, None), "missing")

    def test_only_the_checksum_changed(self):
        # Two reads in the same second can have the same rendered anchor.
        location = replace(demo.DOCUMENT.location, checksum="different")
        same, other = render(document=replace(demo.DOCUMENT, location=location),
                             review=replace(demo.REVIEW, checksum="different"))
        self.assertEqual(same.request, self.request)
        self.check(observe(same.request, other), "changed")
        repeated, unchanged = render(now=103)
        self.check(observe(repeated.request, unchanged), "confirmed", 10)

    def test_overwrite_and_dropped_evidence_are_observed_changes(self):
        original = demo.assignment(self.request.id, 9, "abstain")
        for other in (replace(self.request, instructions="Another task"),
                      replace(self.request, permission="workspace-write"),
                      replace(self.request, untrusted=self.request.untrusted[:-1]),
                      original):
            self.check(observe(other, self.selected), "changed")
            self.check(observe(other, None), "changed")

    def test_unrelated_origin_cannot_explain_matching_bytes(self):
        task = replace(demo.assignment("first", 9, "abstain"), instructions="Another task")
        other, receipt = render(request=task)
        self.assertNotEqual(receipt.assignment, self.selected.assignment)
        self.check(observe(self.request, receipt), "missing")
        self.check(observe(other.request, receipt), "changed")
        self.check(observe(other.request, receipt), "missing", max_age=-1)

    def test_same_issue_and_attempt_in_another_project(self):
        other, receipt = render(repository="sample/alternate")
        self.assertEqual(self.request.issue, other.request.issue)
        self.assertIsNotNone(receipt)
        entry = observe(other.request, receipt, repository="sample/alternate")
        self.check(entry, "missing")
        self.assertEqual(report(receipt, entry, max_age=20)["state"], "confirmed")
        for scope in (dict(vault="another"), dict(issue="other"), dict(attempt="next")):
            self.check(observe(self.request, self.selected, **scope), "missing")

    def test_retry_and_crash_before_receipt(self):
        second, retry = render(attempt="second")
        first_entry = observe(self.request, self.selected)
        self.check(first_entry, "confirmed", 10)
        self.check(observe(second.request, retry), "missing")
        for entry in (None, first_entry):
            self.assertEqual(report(retry, entry, max_age=20),
                             dict(state="missing", matches=None, cache_age_seconds=None))
        self.assertEqual(report(None, first_entry, max_age=20)["state"], "missing")

    def test_expiry_and_age_are_exclusive_at_entry(self):
        self.check(observe(self.request, self.selected, now=119), "confirmed", 24, max_age=25)
        self.check(observe(self.request, self.selected, now=120), "stale", 25, max_age=30)
        self.check(observe(self.request, self.selected), "stale", 10, max_age=0)

    def test_incomplete_observations_cannot_confirm(self):
        for digest in (None, "", "x" * 64, "0" * 63, False):
            self.check(observe(self.request, self.selected, received_digest=digest), "missing")
        for now in (99, True, None, 105.0, 2**53):
            self.check(observe(self.request, self.selected, now=now), "missing")
        for cached in (None, -1, 101, True):
            prepared, spec = render(cached_at=cached)
            self.assertIsNone(spec)
            self.assertEqual(prepared.request, self.request)
        for invalid in (replace(self.selected, cached_at=101),
                        replace(self.selected, rendered_at=110),
                        replace(self.selected, evidence="")):
            self.check(observe(self.request, invalid), "missing")
        self.check(observe(self.request, self.selected), "missing", max_age=True)

    def test_renderer_retains_control_of_access(self):
        with patch("workers.assignment_evidence.Snapshot") as lookup:
            prepared, spec = render(enabled=False)
            lookup.assert_not_called()
            self.assertIsNone(spec)
            self.assertEqual(prepared.request, demo.assignment("first", 9, "abstain"))
        for review in (None, replace(demo.REVIEW, revoked=True),
                       replace(demo.REVIEW, repository="sample/other"),
                       replace(demo.REVIEW, vault="other"), replace(demo.REVIEW, expires_at=100)):
            prepared, spec = render(review=review)
            self.assertIsNone(spec)
            self.assertEqual(prepared.request, demo.assignment("first", 9, "abstain"))

    def test_only_fixed_results_and_age_leave_the_observer(self):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            request = replace(demo.assignment("marker-id", 9, "abstain"),
                              instructions="marker-task")
            prepared, spec = render(request=request)
            entry = observe(prepared.request, spec)
            result = report(spec, entry, max_age=20)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(result, dict(state="confirmed", matches=True, cache_age_seconds=10))
        for marker in ("marker", demo.QUERY.repository, demo.REVIEW.checksum, demo.TABLE,
                       prepared.brief.text):
            self.assertNotIn(marker, repr((asdict(spec), asdict(entry), result)))
        for digest in (spec.evidence, spec.assignment, spec.scope):
            self.assertNotIn(digest, repr((spec, entry, result)))
