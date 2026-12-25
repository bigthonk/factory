"""Offline examples starting with the GitHub adapter's own synthetic checkpoint."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from integrations.exograph.outcomes import GitHub, reconcile


def sample():
    script = Path(__file__).resolve().parents[2] / "github" / "run.py"
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "sample.json"
        subprocess.run([sys.executable, str(script), "--state", str(path)],
                       check=True, capture_output=True)
        return json.loads(path.read_text(encoding="utf-8"))["snapshot"]


def earlier(issue=1, pull=11):
    return dict(repository="example/widgets", issue=str(issue), run="trial", attempt="a",
                revision=f"head-{pull}", record=3, pull=pull, author="worker-1",
                finding="empty-input", position="reported")


def event(seq, kind, *, issue=1, attempt="a", revision="head-11", **extra):
    row = dict(version=1, id=f"e{seq}", issue=str(issue), attempt=attempt,
               seq=seq, event_ms=seq, kind=kind, **extra)
    if kind == "started":
        row.setdefault("x_author", "worker-1")
    else:
        row["revision"] = revision
    return json.dumps(row).encode()


def review(seq, decision, actor="reader", finding="empty-input", **fields):
    fields.setdefault("x_independent", "true")
    return event(seq, "review", x_reviewer=actor, x_finding=finding, x_decision=decision, **fields)


class OutcomeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snapshot = sample()

    def setUp(self):
        self.github = GitHub("example/widgets", "snapshot-1", copy.deepcopy(self.snapshot))
        self.start = event(1, "started", x_pull="11")
        self.rows = [self.start, event(2, "passed"), review(3, "rejected"), event(4, "landed")]

    def test_rejected_finding_survives_landing_and_redelivery(self):
        prior = earlier()
        result = reconcile(prior, self.rows, self.github)
        duplicate = list(reversed(self.rows * 2))
        self.assertEqual(result, reconcile(prior, duplicate, self.github))
        self.assertEqual(result["linked"], earlier())
        self.assertEqual(result["outcome"], "landed")
        self.assertEqual(result["finding_decision"], "rejected")
        self.assertEqual(result["observations"][1], dict(
            event="e3", kind="review", attempt="a", start="e1", pull=11, revision="head-11",
            author="worker-1", reviewer="reader", independent=True, finding="empty-input",
            position="rejected"))
        self.assertEqual([e["event"] for e in result["observations"]], ["e2", "e3", "e4"])
        self.assertEqual(result["github"]["source"], "snapshot-1")
        self.assertEqual(result["github"]["pulls"][0]["merge"], "merge-11")
        self.assertEqual(result["approval"], "required")
        self.assertEqual(result["permissions"], [])
        result["linked"]["author"] = "changed"
        self.assertEqual(prior, earlier())
        self.assertEqual(self.github.snapshot, self.snapshot)

    def test_disagreement_and_content_identity(self):
        prior = dict(earlier(), position="rejected")
        rows = [self.start, review(2, "accepted")]
        accepted = reconcile(prior, rows, self.github)
        self.assertEqual(accepted["finding_decision"], "accepted")
        self.assertEqual(accepted["linked"]["position"], "rejected")
        rows.append(review(3, "rejected", "second"))
        disputed = reconcile(prior, rows, self.github)
        self.assertEqual(disputed["finding_decision"], "disputed")
        self.assertEqual([e["reviewer"] for e in disputed["observations"]], ["reader", "second"])
        self.assertNotEqual(accepted["id"], disputed["id"])
        for key in ("run", "author", "finding"):
            changed = reconcile(dict(prior, **{key: "other"}), rows, self.github)
            self.assertNotEqual(disputed["id"], changed["id"])

    def test_no_self_endorsement_or_unattributed_decision(self):
        rows = [self.start, review(2, "accepted", "WORKER-1"),
                review(3, "rejected", x_independent="false"), event(4, "review"),
                review(5, "accepted", finding="another")]
        result = reconcile(earlier(), rows, self.github)
        self.assertEqual(result["finding_decision"], "unresolved")
        self.assertFalse(result["observations"][0]["independent"])
        self.assertFalse(result["observations"][1]["independent"])

    def test_later_author_does_not_rewrite_independence(self):
        rows = [event(1, "started", x_author="writer"), review(2, "rejected"),
                review(3, "accepted", "second"), review(4, "accepted", "WRITER")]
        before = reconcile(earlier(), rows, self.github)
        self.assertEqual(before["finding_decision"], "disputed")
        self.assertFalse(before["observations"][-1]["independent"])
        rows.append(event(5, "started", attempt="b", x_author="second", x_pull="12"))
        self.assertEqual(reconcile(earlier(), rows[::-1], self.github), before)

    def test_incomplete_references(self):
        prior = earlier()
        del prior["finding"]
        with self.assertRaises(ValueError):
            reconcile(prior, self.rows, self.github)
        with self.assertRaises(ValueError):
            reconcile(earlier(), self.rows, self.github, reverts=[{}])

    def test_no_free_text_or_permission_passthrough(self):
        prior = dict(earlier(), approved=True, comment="do something")
        rows = [self.start, review(2, "accepted", x_comment="do something", x_approval="granted")]
        result = reconcile(prior, rows, self.github)
        self.assertEqual(result, reconcile(earlier(), [self.start, review(2, "accepted")], self.github))
        for row in (review(2, "do something"), review(2, "accepted", "do something")):
            with self.assertRaises(ValueError):
                reconcile(prior, [self.start, row], self.github)

    def test_force_update_preserves_old_evidence_only_on_old_head(self):
        rows = [self.start, event(2, "passed", revision="before"),
                review(3, "accepted", revision="before"), event(4, "landed")]
        current = reconcile(earlier(), rows, self.github)
        self.assertEqual(current["finding_decision"], "unresolved")
        old = reconcile(dict(earlier(), revision="before"), rows, self.github)
        self.assertEqual(old["finding_decision"], "accepted")
        self.assertEqual(old["outcome"], "superseded")
        self.assertEqual(old["github"]["pulls"][0]["revision"], "head-11")
        self.assertEqual(old["observations"][0]["revision"], "before")
        self.assertNotEqual(old["id"], current["id"])

    def test_open_even_when_green_and_v1_reports_landing(self):
        snapshot = self.github.snapshot
        snapshot["commits/head-21/check-runs"] = copy.deepcopy(snapshot["commits/head-11/check-runs"])
        for run in snapshot["commits/head-21/check-runs"]["items"].values():
            run["revision"] = "head-21"
        rows = [event(1, "started", issue=9), event(2, "passed", issue=9, revision="head-21"),
                event(3, "landed", issue=9, revision="head-21")]
        result = reconcile(earlier(9, 21), rows, self.github)
        self.assertEqual(result["github"]["pulls"][0]["checks"], "passed")
        self.assertEqual(result["outcome"], "open")
        self.assertEqual(result["observations"][-1]["kind"], "landed")

    def test_replacement_has_its_own_evidence(self):
        rows = [event(1, "started", issue=7), review(2, "rejected", issue=7, revision="head-18"),
                event(3, "started", issue=7, attempt="b", x_pull="19", x_author="worker-2"),
                review(4, "accepted", issue=7, attempt="b", revision="head-19"),
                event(5, "landed", issue=7, attempt="b", revision="head-19")]
        result = reconcile(earlier(7, 18), rows[::-1], self.github)
        self.assertEqual(result["finding_decision"], "rejected")
        self.assertEqual(result["outcome"], "replaced")
        old, new = result["github"]["pulls"]
        self.assertEqual(old["replacement"], dict(pull=19, strength="stated"))
        self.assertEqual((old["checks"], new["checks"]), ("failed", "passed"))
        self.assertEqual((new["revision"], new["outcome"]), ("head-19", "landed"))
        self.assertEqual(result["observations"][1]["pull"], 19)
        self.github.snapshot["pulls"]["items"]["19"]["replaces"] = []
        uncertain = reconcile(earlier(7, 18), rows, self.github)
        self.assertEqual(uncertain["outcome"], "closed")
        self.assertEqual(len(uncertain["github"]["pulls"]), 1)

    def test_reopen_uncertain_link_and_non_default_merge(self):
        for issue, pull, expected in ((5, 15, "unknown"), (6, 16, "unknown"),
                                      (10, 22, "unknown"), (4, 14, "merged_elsewhere"),
                                      (3, 13, "landed")):
            with self.subTest(issue=issue):
                rows = [event(1, "started", issue=issue)]
                result = reconcile(earlier(issue, pull), rows, self.github)
                self.assertEqual(result["outcome"], expected)
                if issue == 3:
                    self.assertEqual(result["github"]["pulls"][0]["via"], 12)

    def test_later_reversal_preserves_both_sources(self):
        # Add a fictional full-revert relationship between two sample merges.
        revert = dict(repository="example/widgets", source="correction-1", pull=11,
                      revision="head-11", merge="merge-11", by_pull=17, by_revision="head-17")
        original = reconcile(earlier(), self.rows, self.github)
        result = reconcile(earlier(), self.rows, self.github, reverts=[revert, revert])
        self.assertNotEqual(result["id"], original["id"])
        self.assertEqual(result["outcome"], "reverted")
        target = result["github"]["pulls"][0]
        self.assertEqual(target["landing"], "landed")
        self.assertEqual([r["source"] for r in target["reverts"]], ["correction-1"])
        self.assertEqual(result["finding_decision"], "rejected")
        for changes in (dict(merge="old"), dict(revision="before"), dict(by_revision="before"),
                        dict(by_pull=11, by_revision="head-11"), dict(by_pull=21, by_revision="head-21"),
                        dict(repository="another/project")):
            with self.assertRaises(ValueError):
                reconcile(earlier(), self.rows, self.github, reverts=[dict(revert, **changes)])

    def test_unavailable_does_not_promote_a_landing_or_erase_review(self):
        result = reconcile(earlier(), self.rows, None)
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["github"]["issue_status"], "unavailable")
        self.assertEqual(result["finding_decision"], "rejected")
        self.assertNotEqual(result["id"], reconcile(earlier(), self.rows, self.github)["id"])

    def test_rejects_conflicts_and_mismatched_scope(self):
        for rows in (self.rows + [review(3, "accepted")], [event(1, "started", x_pull="12")],
                     [event(1, "started", issue=2)],
                     [self.start, event(2, "started", attempt="b"), event(3, "passed", attempt="b")],
                     [self.start, event(2, "started", issue=2, attempt="b"),
                      event(3, "passed", issue=2, attempt="b")]):
            with self.assertRaises(ValueError):
                reconcile(earlier(), rows, self.github)
        with self.assertRaises(ValueError):
            reconcile(dict(earlier(), repository="another/project"), self.rows, self.github)
