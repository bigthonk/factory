import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fixture import FixtureTransport, load
from outcomes import reconstruct
from reader import Checkpoint, sync


def at(day):
    return "2026-01-%02dT00:00:00Z" % day


class Scenario:
    """Build a small repository. Issues are numbered below 100, pull requests from 100."""

    def __init__(self):
        self.issues, self.events, self.pulls, self.checks = [], [], [], []
        self.commits, self.main = {}, ["root"]

    def issue(self, number, state="open", reason=None):
        self.issues.append(dict(number=number, state=state, state_reason=reason, updated_at=at(28)))

    def event(self, kind, number, day, commit=None):
        self.events.append(dict(id=len(self.events) + 1, event=kind, created_at=at(day),
                                issue=dict(number=number), commit_id=commit))

    def pull(self, number, body="", base="main", created=1, merged=None, closed=None, commits=None, on_main=None):
        self.commits[number] = commits or ["head-%d" % number]
        self.pulls.append(dict(
            number=number, state="closed" if merged or closed else "open", body=body,
            created_at=at(created), updated_at=at(28), merged_at=merged and at(merged),
            merge_commit_sha="merge-%d" % number, head=dict(sha=self.commits[number][-1]), base=dict(ref=base)))
        if merged and (base == "main" if on_main is None else on_main):
            self.main.append("merge-%d" % number)

    def check(self, sha, conclusion, name="tests", suite=1, status="completed"):
        self.checks.append(dict(id=len(self.checks) + 1, name=name, head_sha=sha, status=status,
                                conclusion=conclusion, check_suite=dict(id=suite)))

    def snapshot(self):
        lists = {"issues": self.issues, "issues/events": self.events, "pulls": self.pulls,
                 "commits": [dict(sha=sha) for sha in self.main]}
        for number, shas in self.commits.items():
            lists["pulls/%d/commits" % number] = [dict(sha=sha) for sha in shas]
        data = dict(repository="example/widgets", default_branch="main", lists=lists, check_runs=self.checks)
        with tempfile.TemporaryDirectory() as directory:
            checkpoint = Checkpoint(Path(directory) / "state.json", data["repository"])
            with mock.patch("reader.os.fsync"):  # Nothing here needs to outlive the test.
                sync(FixtureTransport(data), checkpoint, lambda: 0)
            return checkpoint.load()["snapshot"]

    def outcome(self):
        return reconstruct(self.snapshot())


class Case(unittest.TestCase):
    def setUp(self):
        self.s = Scenario()


class SampleTests(unittest.TestCase):
    def test_every_issue_has_the_expected_status(self):
        data = load()
        with tempfile.TemporaryDirectory() as directory:
            checkpoint = Checkpoint(Path(directory) / "state.json", data["repository"])
            sync(FixtureTransport(data), checkpoint, lambda: 0)
            result = reconstruct(checkpoint.load()["snapshot"])
        self.assertEqual({number: row["status"] for number, row in result["issues"].items()}, {
            1: "landed", 2: "landed", 3: "landed", 4: "merged_elsewhere", 5: "reopened",
            6: "landed", 7: "landed", 8: "in_progress", 9: "in_progress", 10: "unknown"})
        self.assertEqual(result["pulls"][18]["replaced_by"], {"pull": 19, "strength": "stated"})


class StackTests(Case):
    def test_stacked_merge_lands_with_its_parent(self):
        s = self.s
        s.issue(1)
        s.pull(101, "Closes #1", base="a", merged=3)
        s.pull(100, base="main", commits=["head-100", "merge-101"])
        self.assertEqual(s.outcome()["issues"][1]["status"], "merged_elsewhere")
        s.pulls[1].update(state="closed", merged_at=at(5))
        s.main.append("merge-100")
        result = s.outcome()
        self.assertEqual(result["pulls"][101]["landing"]["via"], 100)
        self.assertEqual(result["issues"][1]["landed_at"], at(5))

    def test_deep_stack_of_squash_merges(self):
        s = self.s
        s.issue(1)
        s.pull(102, "Closes #1", base="b", merged=3)
        s.pull(101, base="a", merged=4, commits=["head-101", "merge-102"])
        s.pull(100, merged=5, commits=["head-100", "merge-101"])
        result = s.outcome()
        self.assertEqual(result["issues"][1]["landed_at"], at(5))
        self.assertEqual(result["pulls"][102]["landing"]["via"], 100)

    def test_merge_into_a_branch_that_already_landed_is_stranded(self):
        s = self.s
        s.issue(1, "closed", "completed")
        s.pull(100, merged=3)
        s.pull(101, "Closes #1", base="a", merged=4)
        result = s.outcome()
        self.assertEqual(result["pulls"][101]["landing"]["state"], "not_on_default")
        self.assertEqual(result["issues"][1]["status"], "merged_elsewhere")

    def test_landing_time_is_unknown_without_a_carrier(self):
        s = self.s
        s.issue(1)
        s.pull(101, "Closes #1", base="a", merged=3, on_main=True)
        row = s.outcome()["issues"][1]
        self.assertEqual((row["status"], row["landed_at"]), ("landed", None))
        s.event("reopened", 1, 4)
        self.assertEqual(s.outcome()["issues"][1]["status"], "unknown")

    def test_carrier_that_landed_at_an_unknown_time(self):
        s = self.s
        s.pull(102, base="b", merged=3)
        s.pull(101, base="a", merged=4, commits=["merge-102"], on_main=True)
        landing = s.outcome()["pulls"][102]["landing"]
        self.assertEqual((landing["state"], landing["at"]), ("landed", None))

    def test_unread_commit_list_could_hide_an_earlier_landing(self):
        s = self.s
        s.pull(101, base="a", merged=3)
        s.pull(100, merged=5, commits=["merge-101"])
        s.pull(102, merged=7, commits=["merge-101"])
        snapshot = s.snapshot()
        self.assertEqual(reconstruct(snapshot)["pulls"][101]["landing"]["at"], at(5))
        snapshot["pulls/102/commits"] = {"items": {}, "complete": False}
        self.assertEqual(reconstruct(snapshot)["pulls"][101]["landing"]["at"], at(5))
        snapshot = s.snapshot()
        snapshot["pulls/100/commits"] = {"items": {}, "complete": False}
        landing = reconstruct(snapshot)["pulls"][101]["landing"]
        self.assertEqual((landing["state"], landing["at"]), ("landed", None))

    def test_merge_missing_from_history_is_not_called_landed(self):
        self.s.issue(1)
        self.s.pull(100, "Closes #1", merged=3, on_main=False)
        self.assertEqual(self.s.outcome()["issues"][1]["status"], "unknown")

    def test_test_merge_commit_is_not_evidence(self):
        self.s.issue(1)
        self.s.pull(100, "Closes #1")
        self.s.main.append("merge-100")
        result = self.s.outcome()
        self.assertEqual(result["pulls"][100]["landing"]["state"], "not_merged")
        self.assertEqual(result["issues"][1]["status"], "in_progress")

    def test_gaps_make_a_stacked_landing_unknown(self):
        s = self.s
        s.pull(101, base="a", merged=3)
        s.pull(100, merged=5)
        for name in ("commits", "pulls/100/commits"):
            snapshot = s.snapshot()
            self.assertEqual(reconstruct(snapshot)["pulls"][101]["landing"]["state"], "not_on_default")
            snapshot[name] = {"items": {}, "complete": False}
            result = reconstruct(snapshot)["pulls"]
            self.assertEqual(result[101]["landing"]["state"], "unknown")
            self.assertEqual(result[100]["landing"]["state"], "unknown" if name == "commits" else "landed")


class IssueTests(Case):
    def test_reopen_and_second_landing(self):
        s = self.s
        s.issue(1)
        s.pull(100, "Closes #1", merged=3)
        s.event("reopened", 1, 5)
        self.assertEqual(s.outcome()["issues"][1]["status"], "reopened")
        s.pull(101, "Closes #1", created=6, merged=7)
        result = s.outcome()
        self.assertEqual((result["issues"][1]["status"], result["issues"][1]["landed_at"]), ("landed", at(7)))
        self.assertEqual(result["summary"], {"landed": 1})

    def test_dated_landing_after_a_reopen_outranks_an_undated_one(self):
        s = self.s
        s.issue(1)
        s.pull(100, "Closes #1", base="a", merged=3, on_main=True)
        s.event("reopened", 1, 5)
        s.pull(101, "Closes #1", created=6, merged=7)
        row = s.outcome()["issues"][1]
        self.assertEqual((row["status"], row["landed_at"]), ("landed", None))
        self.assertIn("no known time", row["reason"])

    def test_unclear_merge_after_a_reopen_is_unknown(self):
        s = self.s
        s.issue(1)
        s.pull(100, "Closes #1", merged=3)
        s.event("reopened", 1, 5)
        s.pull(101, "Closes #1", created=6, merged=7, on_main=False)
        for state in ("open", "closed"):
            s.issues[0]["state"] = state
            row = s.outcome()["issues"][1]
            self.assertEqual((row["status"], row["reason"]),
                             ("unknown", "cannot tell whether a landing followed the last reopen"))

    def test_superseding_an_issue_is_an_uncertain_association(self):
        s = self.s
        s.issue(1, "closed", "completed")
        s.pull(100, "Supersedes #1", merged=3)
        row = s.outcome()["issues"][1]
        self.assertEqual((row["status"], row["associations"][0]["strength"]), ("unknown", "uncertain"))

    def test_closed_again_without_a_new_landing(self):
        s = self.s
        s.issue(1, "closed", "completed")
        s.pull(100, "Closes #1", merged=3)
        s.event("reopened", 1, 5)
        self.assertEqual(s.outcome()["issues"][1]["status"], "unknown")

    def test_replaced_pull_request(self):
        s = self.s
        s.issue(1)
        s.pull(100, "Closes #1", closed=2)
        s.pull(101, "Closes #1", created=3, closed=4)
        s.pull(102, "Closes #1\nReplaces #101", created=5, merged=6)
        result = s.outcome()
        self.assertEqual(result["pulls"][100]["replaced_by"], {"pull": 101, "strength": "uncertain"})
        self.assertEqual(result["pulls"][101]["replaced_by"], {"pull": 102, "strength": "stated"})
        self.assertIsNone(result["pulls"][102]["replaced_by"])
        self.assertEqual(result["issues"][1]["attempts"], 3)
        self.assertEqual(result["summary"], {"landed": 1})

    def test_two_landings_count_one_issue(self):
        s = self.s
        s.issue(1)
        s.pull(100, "Closes #1", merged=3)
        s.pull(101, "Closes #1", merged=4)
        self.assertEqual(s.outcome()["summary"], {"landed": 1})
        self.assertEqual(s.outcome()["issues"][1]["landed_at"], at(3))

    def test_mention_alone_never_lands_an_issue(self):
        s = self.s
        s.issue(1)
        s.pull(100, "Refs #1 and #77", merged=3)
        result = s.outcome()
        self.assertEqual(result["issues"][1]["status"], "open")
        self.assertEqual(result["issues"][1]["associations"][0]["strength"], "uncertain")
        self.assertEqual(result["pulls"][100]["unresolved_references"], [77])
        s.issues[0].update(state="closed", state_reason="completed")
        self.assertEqual(s.outcome()["issues"][1]["status"], "unknown")
        s.issues[0].update(state_reason="not_planned")
        self.assertEqual(s.outcome()["issues"][1]["status"], "closed_without_landing")

    def test_closing_commit_confirms_a_pull_request(self):
        s = self.s
        s.issue(1, "closed", "completed")
        s.pull(100, merged=3, commits=["shared", "own"])
        s.event("closed", 1, 3, "own")
        row = s.outcome()["issues"][1]
        self.assertEqual((row["status"], row["associations"][0]["strength"]), ("landed", "confirmed"))
        s.pull(101, merged=4, commits=["shared"])
        s.events[0]["commit_id"] = "shared"
        row = s.outcome()["issues"][1]
        self.assertEqual([tie["strength"] for tie in row["associations"]], ["uncertain", "uncertain"])
        self.assertEqual(row["status"], "unknown")

    def test_unread_commit_list_cannot_confirm_a_shared_commit(self):
        s = self.s
        s.issue(1, "closed", "completed")
        s.pull(100, merged=3, commits=["shared", "own"])
        s.pull(101, merged=4, commits=["shared"])
        s.event("closed", 1, 3, "shared")
        snapshot = s.snapshot()
        snapshot["pulls/101/commits"] = {"items": {}, "complete": False}
        row = reconstruct(snapshot)["issues"][1]
        self.assertEqual((row["status"], row["associations"][0]["strength"]), ("unknown", "uncertain"))

    def test_other_signs_of_delivery_outrank_a_stranded_merge(self):
        s = self.s
        s.issue(1, "closed", "completed")
        s.pull(101, "Closes #1", base="a", merged=3)
        self.assertEqual(s.outcome()["issues"][1]["status"], "merged_elsewhere")
        s.event("closed", 1, 4, "direct")
        row = s.outcome()["issues"][1]
        self.assertEqual((row["status"], row["unidentified_commits"]), ("unknown", ["direct"]))
        s.events.clear()
        s.pull(102, "Refs #1", merged=4)
        self.assertEqual(s.outcome()["issues"][1]["status"], "unknown")

    def test_close_without_a_known_pull_request(self):
        s = self.s
        s.issue(1, "closed", "completed")
        self.assertEqual(s.outcome()["issues"][1]["status"], "closed_without_landing")
        s.event("connected", 1, 2)
        row = s.outcome()["issues"][1]
        self.assertEqual((row["status"], row["unidentified_links"]), ("unknown", 1))
        s.event("disconnected", 1, 3)
        self.assertEqual(s.outcome()["issues"][1]["status"], "closed_without_landing")
        s.event("closed", 1, 4, "pushed-directly")
        self.assertEqual(s.outcome()["issues"][1]["status"], "unknown")


class CheckTests(Case):
    def verdict(self):
        return self.s.outcome()["pulls"][100]["checks"]

    def test_green_result_for_an_old_revision(self):
        self.s.pull(100, commits=["old", "new"])
        self.s.check("old", "success")
        row = self.verdict()
        self.assertEqual((row["verdict"], row["revision"], row["other_green_revisions"]), ("missing", "new", ["old"]))
        self.s.check("new", "failure")
        self.assertEqual(self.verdict()["verdict"], "failed")
        self.s.check("new", "success")
        self.assertEqual(self.verdict()["verdict"], "passed")

    def test_failed_check_does_not_change_a_landing(self):
        self.s.issue(1)
        self.s.pull(100, "Closes #1", merged=3)
        self.s.check("head-100", "failure")
        result = self.s.outcome()
        self.assertEqual(result["pulls"][100]["checks"]["failing"], ["tests"])
        self.assertEqual(result["issues"][1]["status"], "landed")

    def test_verdicts(self):
        for runs, expected in (
            ([], "missing"),
            ([("success", "completed")], "passed"),
            ([("success", "completed"), ("failure", "completed")], "failed"),
            ([("success", "completed"), ("cancelled", "completed")], "failed"),
            ([("success", "completed"), ("a-new-conclusion", "completed")], "failed"),
            ([("success", "completed"), (None, "in_progress")], "pending"),
            ([("success", "completed"), ("skipped", "completed")], "passed"),
            ([("skipped", "completed"), ("neutral", "completed")], "inconclusive"),
        ):
            with self.subTest(expected=expected, runs=runs):
                self.s = Scenario()
                self.s.pull(100)
                for number, (conclusion, status) in enumerate(runs):
                    self.s.check("head-100", conclusion, name="job-%d" % number, status=status)
                self.assertEqual(self.verdict()["verdict"], expected)

    def test_same_name_in_another_suite_is_another_check(self):
        self.s.pull(100)
        self.s.check("head-100", "failure", suite=1)
        self.s.check("head-100", "success", suite=2)
        self.assertEqual(self.verdict()["verdict"], "failed")

    def test_incomplete_list_is_never_green(self):
        self.s.pull(100)
        for conclusion in ("success", "failure"):
            self.s.check("head-100", conclusion)
            snapshot = self.s.snapshot()
            snapshot["commits/head-100/check-runs"]["complete"] = False
            self.assertEqual(reconstruct(snapshot)["pulls"][100]["checks"]["verdict"], "unknown")


if __name__ == "__main__":
    unittest.main()
