import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from export import TOPICS, read, when
from stalled import Graph, render, triage
from synthetic import AS_OF, SAMPLE, at, issue, linked, listing, page, pull, review, run, sample, suite, thread

HERE = Path(__file__).parent


def setUpModule():
    global EXPORT
    directory = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(directory.cleanup)
    EXPORT = Path(directory.name) / "export.json"


def report(*pages, trunks=(), shared=(), as_of=AS_OF, patience=4):
    EXPORT.write_text(json.dumps(list(pages)), encoding="utf-8")
    pulls, partial = read([EXPORT], trunks, shared)
    return triage(pulls, partial, when(as_of), patience)


def by_pull(result):
    return {row["pull"]: row for status in ("actionable", "waiting", "unknown") for row in result[status]}


def row(raw, *others, **options):
    return by_pull(report(page(raw, *others), **options))["demo/app#%d" % raw["number"]]


def checks(*runs, **options):
    return row(pull(1, suites=[suite(*runs)]), **options)


class Case(unittest.TestCase):
    def expect(self, found, status, category, role, action=None):
        self.assertEqual((status, category, role), (found["status"], found["category"], found["next_role"]))
        if action:
            self.assertIn(action, found["action"])


class ScenarioTests(Case):
    """Each replay the issue asks for, from the committed export."""

    @classmethod
    def setUpClass(cls):
        pulls, partial = read([SAMPLE])
        cls.report = triage(pulls, partial, when(AS_OF))
        cls.rows = by_pull(cls.report)

    def check(self, number, status, category, role, action, reason):
        found = self.rows["demo/app#%d" % number]
        self.expect(found, status, category, role)
        self.assertEqual((action, reason), (found["action"], found["reason"]))
        self.assertEqual("head-%d" % number, found["head"])
        return found

    def test_new_commit_after_approval(self):
        found = self.check(11, "actionable", "outdated_approval", "reviewer", "review the current head head-11",
                           "the approval covers head-11-old, and nobody has been asked")
        self.assertEqual("2026-02-09T13:00:00Z", found["last_progress"]["at"])

    def test_superseded_failed_check(self):
        found = self.check(12, "actionable", "awaiting_merge", "operator", "decide whether to merge head-12",
                           "nothing in the export blocks it")
        self.assertEqual(['"unit" failed on this head, then passed on a rerun'], found["notes"])

    def test_draft(self):
        found = self.check(13, "waiting", "draft", "owner", "finish the draft",
                           "the owner has not marked it ready")
        self.assertEqual(["failing_checks", "missing_review"], [step["category"] for step in found["then"]])

    def test_stacked_changes(self):
        self.check(14, "actionable", "failing_checks", "owner", 'fix "unit"',
                   "failed on the current head head-14 with no passing run there")
        self.check(15, "waiting", "pending_dependency", "demo/app#14", "land demo/app#14",
                   "this change is stacked on it")
        self.check(16, "waiting", "pending_dependency", "demo/app#15", "land demo/app#15",
                   "this change is stacked on it")

    def test_genuine_conflict(self):
        self.check(17, "actionable", "conflict", "owner", "resolve the conflict with the base branch",
                   "GitHub cannot merge head-17 cleanly")

    def test_flaky_retry(self):
        self.check(18, "actionable", "failing_checks", "operator", 'rerun "unit" once',
                   "it passed and then failed on the same head head-18, so the result looks flaky; "
                   "GitHub would still allow a merge")

    def test_missing_owner(self):
        self.check(20, "actionable", "missing_owner", "operator",
                   "assign someone to resolve the conflict with the base branch",
                   "nobody is assigned and no personal account wrote it")

    def test_linked_issue_dependency(self):
        self.check(21, "waiting", "pending_dependency", "demo/app#14", "land demo/app#14",
                   "demo/app#5 is blocked by open issue demo/app#4")

    def test_refused_checks_are_unknown_not_absent(self):
        found = self.rows["demo/app#22"]
        self.expect(found, "unknown", "unknown", "operator")
        self.assertEqual(["checks"], list(found["unknown"]))
        self.assertEqual([], found["notes"])

    def test_worklist_ranks_age_times_downstream_work(self):
        self.assertEqual([14, 17, 19, 20, 12, 18, 11],
                         [int(row["pull"].split("#")[1]) for row in self.report["actionable"]])
        first, second = self.report["actionable"][:2]
        self.assertEqual((33.0, {"pulls": 3, "issues": 0}, 132.0),
                         (first["idle_hours"], first["downstream"], first["delay_hours"]))
        self.assertEqual(({"pulls": 0, "issues": 1}, 66.0), (second["downstream"], second["delay_hours"]))

    def test_committed_sample_matches_its_builder(self):
        self.assertEqual(sample(), json.loads(SAMPLE.read_text(encoding="utf-8")))


class CheckTests(Case):
    def test_app_suite_can_fail_or_start_before_listing_jobs(self):
        failed = suite(workflow=None, app="lint", conclusion="FAILURE")
        active = suite(workflow=None, app="build", status="IN_PROGRESS", conclusion=None, created=at(10, 11))
        with self.subTest("failed"):
            found = row(pull(1, suites=[failed]))
            self.expect(found, "actionable", "failing_checks", "operator", '"lint"')
            self.assertIn("failure", found["reason"])
        with self.subTest("active"):
            self.expect(row(pull(1, suites=[active])), "waiting", "pending_checks", "ci", 'finish "build"')

    def test_non_text_conclusions_only_affect_their_own_checks(self):
        for bad in (suite(dict(run(1), conclusion={})), suite(run(1), conclusion=[])):
            with self.subTest(suite=bad):
                rows = by_pull(report(page(pull(1, suites=[bad]), pull(2))))
                self.expect(rows["demo/app#1"], "unknown", "unknown", "operator")
                self.assertIn("checks", rows["demo/app#1"]["unknown"])
                self.assertEqual("awaiting_merge", rows["demo/app#2"]["category"])

    def test_malformed_status_or_contexts_leave_checks_unknown(self):
        for status in (False, [], {"contexts": {}}, {"contexts": ""}, {"contexts": 0}):
            with self.subTest(status=status):
                raw = pull(1)
                raw["commits"]["nodes"][0]["commit"]["status"] = status
                found = row(raw, pull(2))
                self.expect(found, "unknown", "unknown", "operator")
                self.assertIn("checks", found["unknown"])

    def test_retry_in_progress_is_waiting(self):
        found = checks(run(1, conclusion="FAILURE"), run(2, conclusion=None, start=at(10, 11)))
        self.expect(found, "waiting", "pending_checks", "ci")

    def test_queued_retry_without_a_start_time_supersedes(self):
        found = checks(run(1, conclusion="FAILURE"), dict(run(2, conclusion=None), startedAt=None, status="QUEUED"),
                       patience=100)
        self.expect(found, "waiting", "pending_checks", "ci")

    def test_check_running_past_patience_is_actionable(self):
        self.expect(checks(run(1, conclusion=None)), "actionable", "pending_checks", "ci")

    def test_a_new_job_does_not_reset_the_clock_of_an_old_one(self):
        old, new = run(1, conclusion=None), run(2, name="lint", conclusion=None, start=at(10, 11))
        self.expect(checks(old, new), "actionable", "pending_checks", "ci")
        self.expect(checks(old, run(2, name="lint", start=at(10, 10), end=at(10, 11))), "actionable", "pending_checks", "ci")
        self.expect(checks(new), "waiting", "pending_checks", "ci")

    def test_another_result_or_failing_again_does_not_give_the_owner_more_time(self):
        first = run(1, conclusion="FAILURE")
        for later in (run(2, name="lint", start=at(10, 10), end=at(10, 11)),
                      run(2, conclusion="FAILURE", start=at(10, 10), end=at(10, 11))):
            self.expect(checks(first, later), "actionable", "failing_checks", "owner", "fix")
        self.expect(checks(run(1, conclusion="FAILURE", start=at(10, 10), end=at(10, 11))),
                    "waiting", "failing_checks", "owner")

    def test_a_queued_rerun_is_timed_from_the_end_of_the_last_run(self):
        queued = dict(run(2, conclusion=None), startedAt=None, status="QUEUED")
        self.expect(checks(run(1, conclusion="FAILURE", end=at(10, 11)), queued), "waiting", "pending_checks", "ci")
        self.expect(checks(run(1, conclusion="FAILURE"), queued), "actionable", "pending_checks", "ci")

    def test_a_workflow_between_jobs_is_not_finished(self):
        def found(conclusion, end):
            done = run(1, conclusion=conclusion, start=at(9, 1), end=end)
            return row(pull(1, suites=[suite(done, status="IN_PROGRESS", conclusion=None)]))
        self.expect(found("SUCCESS", at(10, 11)), "waiting", "pending_checks", "ci", 'finish "tests"')
        self.expect(found("SUCCESS", at(9, 2)), "actionable", "pending_checks", "ci")
        self.expect(found("FAILURE", at(9, 2)), "actionable", "failing_checks", "owner", 'fix "unit"')

    def test_failing_twice_is_genuine(self):
        found = checks(run(1, conclusion="FAILURE"), run(2, conclusion="FAILURE", start=at(9, 3), end=at(9, 4)))
        self.expect(found, "actionable", "failing_checks", "owner", "fix")

    def test_repeated_flakiness_goes_to_the_owner(self):
        found = checks(run(1, conclusion="FAILURE"), run(2, start=at(9, 3), end=at(9, 4)),
                       run(3, conclusion="FAILURE", start=at(9, 5), end=at(9, 6)))
        self.expect(found, "actionable", "failing_checks", "owner", "reliable")

    def test_overlapping_jobs_with_one_name_do_not_hide_a_failure(self):
        found = checks(run(1, conclusion="FAILURE", start=at(9, 1), end=at(9, 3)), run(2, start=at(9, 2), end=at(9, 4)))
        self.expect(found, "actionable", "failing_checks", "owner", "fix")

    def test_same_name_in_another_workflow_does_not_supersede(self):
        found = row(pull(1, suites=[suite(run(1, conclusion="FAILURE")),
                                    suite(run(2, start=at(9, 5), end=at(9, 6)), workflow="docs")]))
        self.expect(found, "actionable", "failing_checks", "owner", "fix")

    def test_a_failed_workflow_whose_jobs_passed_is_not_ready(self):
        for conclusion in ("FAILURE", "CANCELLED", "TIMED_OUT"):
            found = row(pull(1, suites=[suite(run(1), conclusion=conclusion)]))
            self.expect(found, "actionable", "failing_checks", "operator", 'open "tests"')
            again = suite(run(2, start=at(9, 5), end=at(9, 6)), created=at(9, 5))
            self.assertEqual("awaiting_merge",
                             row(pull(1, suites=[suite(run(1), conclusion=conclusion), again]))["category"])
        found = row(pull(1, suites=[suite(run(1, conclusion="FAILURE"), conclusion="FAILURE")]))
        self.assertNotIn("open", str(found["then"]))

    def test_a_newer_run_of_a_workflow_does_not_reset_the_clock_of_a_stuck_one(self):
        stuck = suite(run(1), status="IN_PROGRESS", conclusion=None)
        newer = suite(run(2, name="lint", start=at(10, 10), end=at(10, 11)), created=at(10, 10))
        self.expect(row(pull(1, suites=[stuck, newer])), "actionable", "pending_checks", "ci")

    def test_a_job_that_ended_before_a_failure_does_not_replace_it(self):
        found = checks(run(1, conclusion="FAILURE", end=at(9, 4)), run(2, conclusion="SKIPPED", start=None, end=at(9, 2)))
        self.expect(found, "actionable", "failing_checks", "owner", "fix")
        self.assertEqual([], found["notes"])

    def test_two_workflows_with_one_name_stay_apart(self):
        found = row(pull(1, suites=[suite(run(1, conclusion="FAILURE"), number=1),
                                    suite(run(2, start=at(9, 5), end=at(9, 6)), number=2, created=at(9, 5))]))
        self.expect(found, "actionable", "failing_checks", "owner", "fix")

    def test_a_skipped_rerun_is_not_called_a_pass(self):
        found = checks(run(1, conclusion="FAILURE"), run(2, conclusion="SKIPPED", start=at(9, 3), end=at(9, 4)))
        self.assertEqual(['"unit" failed on this head, and a later run was skipped or neutral'], found["notes"])
        found = checks(run(1, conclusion="CANCELLED"), run(2, start=at(9, 3), end=at(9, 4)))
        self.assertEqual([], found["notes"])

    def test_a_newer_unfinished_suite_is_a_retry(self):
        found = row(pull(1, suites=[suite(run(1, conclusion="FAILURE")),
                                    suite(status="QUEUED", conclusion=None, created=at(10, 11))]))
        self.expect(found, "waiting", "pending_checks", "ci")

    def test_cancelled_is_rerun_once_then_investigated(self):
        self.expect(checks(run(1, conclusion="CANCELLED")), "actionable", "failing_checks", "operator", "rerun")
        found = checks(run(1, conclusion="CANCELLED"), run(2, conclusion="TIMED_OUT", start=at(9, 3), end=at(9, 4)))
        self.expect(found, "actionable", "failing_checks", "operator", "keeps stopping")

    def test_workflow_waiting_for_approval(self):
        found = row(pull(1, suites=[suite(conclusion="ACTION_REQUIRED")]))
        self.expect(found, "actionable", "failing_checks", "operator", "may run")

    def test_workflow_that_never_ran_is_investigated_and_unused_app_suite_is_not(self):
        unused = suite(workflow=None, app="helper", status="QUEUED", conclusion=None)
        found = row(pull(1, suites=[suite(conclusion="STARTUP_FAILURE"), unused]))
        self.expect(found, "actionable", "failing_checks", "operator", 'why "tests" never ran')
        self.assertEqual("awaiting_merge", row(pull(1, suites=[suite(run(1)), unused]))["category"])

    def test_an_unrelated_job_in_a_newer_suite_does_not_hide_a_failure(self):
        found = row(pull(1, suites=[
            suite(run(1, conclusion="FAILURE"), conclusion="FAILURE"),
            suite(run(2, name="lint", conclusion=None, start=at(10, 11)), status="IN_PROGRESS",
                  conclusion=None, created=at(10, 11))]))
        self.expect(found, "actionable", "failing_checks", "owner", 'fix "unit"')

    def test_a_newer_suite_replaces_one_that_never_ran(self):
        found = row(pull(1, suites=[suite(conclusion="ACTION_REQUIRED"), suite(run(1), created=at(9, 2))]))
        self.assertEqual(("awaiting_merge", []), (found["category"], found["notes"]))

    def test_no_checks_is_a_noted_negative_result(self):
        found = row(pull(1, suites=[]))
        self.assertEqual("awaiting_merge", found["category"])
        self.assertEqual(["no checks are reported on this head"], found["notes"])

    def test_commit_statuses_count(self):
        for state, category in (("FAILURE", "failing_checks"), ("PENDING", "pending_checks"), ("SUCCESS", "awaiting_merge")):
            found = row(pull(1, statuses=[{"context": "build", "state": state, "createdAt": at(9, 2)}]))
            self.assertEqual(category, found["category"])

    def test_results_for_another_head_are_not_used(self):
        raw = pull(1, suites=[suite(run(1, conclusion="FAILURE"))], headRefOid="head-new",
                   reviews=[review(commit="head-new")])
        found = row(raw)
        self.expect(found, "unknown", "unknown", "operator")

    def test_a_failure_in_a_partial_list_is_unknown_but_named(self):
        part = suite(run(1, conclusion="FAILURE"))
        part["checkRuns"]["pageInfo"]["hasNextPage"] = True
        found = row(pull(1, suites=[part]))
        self.expect(found, "unknown", "unknown", "operator")
        self.assertEqual(['"unit" failed among the checks that were read'], found["notes"])

    def test_every_bad_result_in_a_partial_list_is_named(self):
        def after(*runs, **options):
            part = suite(*runs, **options)
            part["checkRuns"]["pageInfo"]["hasNextPage"] = True
            return row(pull(1, suites=[part]))["notes"]
        bad, again = run(2, conclusion="FAILURE", start=at(9, 5), end=at(9, 6)), dict(start=at(9, 7), end=at(9, 8))
        failed = '"unit" failed among the checks that were read'
        self.assertEqual([failed], after(run(1), bad))
        self.assertEqual([failed], after(run(1), bad, run(3, conclusion="FAILURE", **again)))
        self.assertEqual(['"unit" ended without passing among the checks that were read'],
                         after(run(1, conclusion="CANCELLED")))
        self.assertEqual(['"tests" ended without passing among the checks that were read'],
                         after(run(1), conclusion="FAILURE"))
        self.assertEqual(['"unit" had not finished among the checks that were read'], after(run(1, conclusion=None)))


class ReviewTests(Case):
    def test_requested_changes_without_a_commit_do_not_imply_an_older_head(self):
        found = row(pull(1, reviews=[review("CHANGES_REQUESTED")]))
        self.expect(found, "actionable", "unresolved_review", "reviewer")
        self.assertEqual("changes were requested on an unknown head, and nobody has been asked", found["reason"])

    def test_partial_assignee_list_cannot_prove_an_owner_is_missing(self):
        shared = ["shared%d" % n for n in range(10)]
        assignees = listing(*({"login": login} for login in shared), more=True)
        found = row(pull(1, author=None, assignees=assignees, mergeable="CONFLICTING"), shared=shared)
        self.assertEqual("unknown", found["owner"])
        self.assertIn("ownership", found["unknown"])
        self.assertEqual("conflict", found["category"])
        query = (HERE / "export.graphql").read_text(encoding="utf-8")
        self.assertRegex(query, r"assignees\([^)]*\)\s*\{\s*pageInfo\s*\{\s*hasNextPage")

    def test_approval_of_an_old_head_that_github_still_accepts(self):
        found = row(pull(1, reviews=[review(commit="old")], reviewDecision="APPROVED"))
        self.expect(found, "actionable", "outdated_approval", "reviewer")

    def test_requested_review_waits_then_is_actionable(self):
        raw = pull(1, reviews=[], requested=at(10, 10))
        self.expect(row(raw), "waiting", "missing_review", "reviewer")
        self.expect(row(raw, patience=1), "actionable", "missing_review", "reviewer")

    def test_requested_changes_turn_to_the_reviewer_after_a_push(self):
        self.expect(row(pull(1, reviews=[review("CHANGES_REQUESTED", "head-1")])),
                    "actionable", "unresolved_review", "owner")
        self.expect(row(pull(1, reviews=[review("CHANGES_REQUESTED", "old")])),
                    "actionable", "unresolved_review", "reviewer")

    def test_a_refused_review_commit_is_not_called_an_older_head(self):
        raw = pull(1, reviews=[{"state": "CHANGES_REQUESTED", "submittedAt": at(9, 3), "commit": None}])
        path = ["repository", "pullRequests", "nodes", 0, "latestOpinionatedReviews", "nodes", 0, "commit"]
        for refused in (path, path + ["oid"]):
            raw["latestOpinionatedReviews"]["nodes"][0]["commit"] = {"oid": None}
            found = report(page(copy.deepcopy(raw), errors=[{"path": refused}]))["unknown"][0]
            self.assertEqual((["reviews"], []), (list(found["unknown"]), found["then"]))

    def test_refused_requests_do_not_mean_that_nobody_was_asked(self):
        raw = pull(1, reviews=[review("CHANGES_REQUESTED", "old")], requested=at(10, 11), reviewRequests=None)
        found = by_pull(report(page(raw, errors=[{
            "path": ["repository", "pullRequests", "nodes", 0, "reviewRequests"]}])))["demo/app#1"]
        self.expect(found, "waiting", "unresolved_review", "reviewer")
        self.assertIn("whether anyone was asked is not known", found["reason"])
        self.assertEqual(["reviews"], list(found["unknown"]))

    def test_an_open_thread_with_no_readable_comment_still_blocks(self):
        found = row(pull(1, threads=[{"isResolved": False, "comments": {"nodes": []}}]))
        self.expect(found, "actionable", "unresolved_review", "operator", "whose turn")
        self.assertEqual(["review threads"], list(found["unknown"]))

    def test_the_oldest_open_thread_sets_the_clock(self):
        self.expect(row(pull(1, threads=[thread(), thread(created=at(10, 11))])),
                    "actionable", "unresolved_review", "owner")
        self.expect(row(pull(1, threads=[thread(created=at(10, 11))])), "waiting", "unresolved_review", "owner")

        for second, status in ((at(9, 5), "actionable"), (at(10, 11), "waiting")):
            changes = [review("CHANGES_REQUESTED", "head-1", at(10, 11)), review("CHANGES_REQUESTED", "head-1", second)]
            self.expect(row(pull(1, reviews=changes)), status, "unresolved_review", "owner")

    def test_a_reviewer_gets_time_from_the_last_progress(self):
        late = dict(reviews=[], requested=at(9, 1))
        self.expect(row(pull(1, **late)), "actionable", "missing_review", "reviewer")
        self.expect(row(pull(1, committed=at(10, 11), **late)), "waiting", "missing_review", "reviewer")
        answered = [thread("author", created=at(9, 5)), thread("author", created=at(10, 11))]
        self.expect(row(pull(1, threads=answered)), "actionable", "unresolved_review", "reviewer")

    def test_unread_dismissals_are_a_gap(self):
        raw = pull(1, reviews=[], withdrawn=[("CHANGES_REQUESTED", "old")])
        raw["dismissed"]["pageInfo"]["hasPreviousPage"] = True
        found = row(raw)
        self.assertEqual(("unknown", ["reviews"]), (found["status"], list(found["unknown"])))

    def test_thread_turn_follows_the_last_comment(self):
        self.expect(row(pull(1, threads=[thread()])), "actionable", "unresolved_review", "owner")
        self.expect(row(pull(1, threads=[thread("author")])), "actionable", "unresolved_review", "reviewer")
        self.expect(row(pull(1, threads=[thread("author")]), shared=["Author"]),
                    "actionable", "missing_owner", "operator")

    def test_an_assignee_can_answer_a_thread(self):
        raw = pull(1, assignees=listing({"login": "worker"}), threads=[thread("worker")])
        self.expect(row(raw), "actionable", "unresolved_review", "reviewer")

    def test_one_approval_can_be_too_few(self):
        found = row(pull(1, reviewDecision="REVIEW_REQUIRED", mergeStateStatus="BLOCKED"))
        self.expect(found, "actionable", "missing_review", "reviewer", "further approval")

    def test_dismissed_request_for_changes_is_not_an_approval(self):
        found = row(pull(1, reviews=[], withdrawn=[("CHANGES_REQUESTED", "old")]))
        self.expect(found, "actionable", "missing_review", "reviewer")

    def test_verdicts_the_export_does_not_show_are_unknown(self):
        for decision in ("APPROVED", "CHANGES_REQUESTED"):
            found = row(pull(1, reviews=[], reviewDecision=decision))
            self.assertEqual(("unknown", ["reviews"]), (found["status"], list(found["unknown"])))


class DependencyTests(Case):
    def test_a_blocker_without_a_closer_wins_in_either_order(self):
        closer = pull(2, closes=[issue(9)])

        def blocked(*numbers):
            return row(pull(1, closes=[issue(8, blocked_by=[linked(n) for n in numbers])]), closer)

        found = blocked(9, 10)
        self.assertEqual(found, blocked(10, 9))
        self.expect(found, "actionable", "pending_dependency", "operator", "get demo/app#10 moving")
        self.assertEqual("land demo/app#2", found["then"][0]["action"])

    def test_missing_open_parent_leaves_counts_and_landing_order_unsettled(self):
        child = pull(2, base="part", parents=[{"number": 1, "state": "OPEN"}])
        result = report(page(child))
        self.assertFalse(result["downstream_is_exact"])
        self.assertEqual(["demo/app"], result["incomplete_lists"])
        found = by_pull(result)["demo/app#2"]
        self.assertIn("demo/app#1", found["unknown"]["dependencies"])
        self.assertNotEqual("land demo/app#1", found["action"])
        pulls, _ = read([EXPORT])
        self.assertNotIn("demo/app#2", Graph(pulls).landable)
        self.assertTrue(report(page(child, more=True), page(pull(1), total=2))["downstream_is_exact"])

    def test_own_work_on_a_stacked_change_is_not_hidden(self):
        child = pull(2, base="part", parents=[{"number": 1, "state": "OPEN"}], mergeable="CONFLICTING")
        found = row(child, pull(1))
        self.expect(found, "actionable", "conflict", "owner")
        self.assertEqual("land demo/app#1", found["then"][0]["action"])

    def test_base_that_already_landed_or_vanished(self):
        merged = pull(1, base="part", parents=[{"number": 9, "state": "MERGED"}])
        self.expect(row(merged), "actionable", "pending_dependency", "owner", "live base")
        self.assertEqual("awaiting_merge", row(merged, trunks=["part"])["category"])
        self.expect(row(pull(1, base="part", baseRef=None)), "actionable", "pending_dependency", "owner", "live base")

    def test_an_ownerless_draft_still_waits(self):
        found = row(pull(1, isDraft=True, author=None))
        self.expect(found, "waiting", "draft", "owner")
        self.assertEqual("missing_owner", found["then"][0]["category"])

    def test_dependency_loop(self):
        found = row(pull(1, base="b", parents=[{"number": 2, "state": "OPEN"}]),
                    pull(2, base="a", parents=[{"number": 1, "state": "OPEN"}]))
        self.expect(found, "actionable", "pending_dependency", "operator", "loop")
        self.assertEqual({"pulls": 1, "issues": 0}, found["downstream"])

    def test_another_way_to_close_an_issue_breaks_a_loop(self):
        first = pull(1, base="b", parents=[{"number": 2, "state": "OPEN"}], closes=[issue(8)])
        second = pull(2, closes=[issue(9, blocked_by=[linked(8)])])
        self.expect(row(second, first), "actionable", "pending_dependency", "operator", "loop")
        self.expect(row(second, first, pull(3, closes=[issue(8)])), "waiting", "pending_dependency",
                    "demo/app#3", "land demo/app#3")  # Not #1, which needs #2 first.
        third = pull(3, closes=[issue(8)])
        self.assertEqual({"pulls": 0, "issues": 0}, row(first, second, third)["downstream"])
        self.assertEqual({"pulls": 2, "issues": 0}, row(third, first, second)["downstream"])
        self.expect(row(pull(4, closes=[issue(9, blocked_by=[linked(8)])]), pull(3, closes=[issue(8)]),
                        pull(5, closes=[issue(8)])), "waiting", "pending_dependency", "demo/app#3 or demo/app#5")

    def test_unread_parents_make_counts_inexact(self):
        child = pull(2, base="part", parents=[{"number": 1, "state": "OPEN"}])
        child["baseRef"]["associatedPullRequests"]["pageInfo"]["hasNextPage"] = True
        result = report(page(pull(1), child))
        self.assertFalse(result["downstream_is_exact"])
        self.assertEqual(["dependencies"], list(by_pull(result)["demo/app#2"]["unknown"]))

    def test_closing_both_ends_of_a_dependency_is_not_a_loop(self):
        both = pull(1, closes=[issue(8, blocking=[linked(9)]), issue(9, blocked_by=[linked(8)])])
        other = pull(2, closes=[issue(8, blocking=[linked(9)])])
        self.assertEqual("awaiting_merge", row(both, other)["category"])
        self.assertEqual({"pulls": 0, "issues": 1}, row(other, both)["downstream"])
        self.assertEqual({"pulls": 0, "issues": 0}, row(both, other)["downstream"])

    def test_an_issue_is_not_counted_for_a_change_that_lands_after_it(self):
        late = pull(1, base="b", parents=[{"number": 2, "state": "OPEN"}], closes=[issue(8, blocking=[linked(9)])])
        early = pull(2, closes=[issue(9, blocked_by=[linked(8)])])
        self.assertEqual({"pulls": 0, "issues": 0}, row(late, early, pull(3, closes=[issue(8)]))["downstream"])

    def test_a_link_readable_from_one_end_still_counts(self):
        needed, later = pull(1, closes=[issue(8, blocking=[linked(9)])]), pull(2, closes=[issue(9)])
        self.expect(row(later, needed), "waiting", "pending_dependency", "demo/app#1")
        self.assertEqual({"pulls": 1, "issues": 0}, row(needed, later)["downstream"])

    def test_blocking_issue_with_no_pull_request(self):
        found = row(pull(1, closes=[issue(8, blocked_by=[linked(9), linked(7, "CLOSED")])]))
        self.expect(found, "actionable", "pending_dependency", "operator", "get demo/app#9 moving")

    def test_blocker_this_account_cannot_see(self):
        hidden = issue(8)
        hidden["issueDependenciesSummary"]["blockedBy"] = 1
        result = report(page(pull(1, closes=[hidden])))
        self.assertEqual(["dependencies"], list(result["unknown"][0]["unknown"]))
        self.assertIn("holds up at least 0", render(result, 5))

    def test_parent_missing_from_the_export_is_not_hidden(self):
        found = row(pull(2, base="part", parents=[{"number": 1, "state": "OPEN"}]))
        self.expect(found, "actionable", "pending_dependency", "demo/app#1")


class OtherTests(Case):
    def test_bad_numbers_cannot_replace_a_pull_or_forge_a_parent(self):
        for number in (1.5, True, "1"):
            with self.subTest(number=number):
                result = report(page(pull(1), dict(pull(2), number=number), total=1))
                self.assertEqual("head-1", by_pull(result)["demo/app#1"]["head"])
                self.assertEqual(["demo/app"], result["incomplete_lists"])
                child = pull(2, base="part", parents=[{"number": number, "state": "OPEN"}])
                self.assertIn("dependencies", row(child, pull(1))["unknown"])

    def test_unknown_merge_enums_are_not_clean(self):
        for field in ("mergeable", "mergeStateStatus"):
            for value in (True, "UNRECOGNIZED", {}):
                with self.subTest(field=field, value=value):
                    found = row(pull(1, **{field: value}))
                    self.expect(found, "unknown", "unknown", "operator")
                    self.assertIn("mergeability", found["unknown"])

    def test_only_boolean_page_flags_prove_completeness(self):
        for key, flag in (("reviewThreads", "hasNextPage"), ("dismissed", "hasPreviousPage")):
            with self.subTest(key=key):
                raw = pull(1)
                raw[key]["pageInfo"][flag] = 0
                self.expect(row(raw), "unknown", "unknown", "operator")
        self.assertEqual(["demo/app"], report(page(pull(1), more=0))["incomplete_lists"])

    def test_merge_states(self):
        self.expect(row(pull(1, mergeStateStatus="BEHIND")), "actionable", "behind_base", "owner")
        self.expect(row(pull(1, mergeStateStatus="BLOCKED")), "actionable", "unexplained_block", "operator")
        self.expect(row(pull(1, mergeable="UNKNOWN", mergeStateStatus="UNKNOWN")), "unknown", "unknown", "operator")
        for field in ({"mergeQueueEntry": {"enqueuedAt": at(10, 11)}}, {"autoMergeRequest": {"enabledAt": at(10, 11)}}):
            self.expect(row(pull(1, **field)), "waiting", "awaiting_merge", "operator")
            self.expect(row(pull(1, **field), patience=1), "actionable", "awaiting_merge", "operator")

    def test_every_refused_field_is_unknown_and_never_ready(self):
        base = ["repository", "pullRequests", "nodes", 0]
        commit = ["commits", "nodes", 0, "commit"]
        for topic, path in (("mergeability", ["mergeable"]), ("mergeability", ["mergeStateStatus"]),
                            ("merge requests", ["mergeQueueEntry"]), ("merge requests", ["autoMergeRequest"]),
                            ("reviews", ["reviewDecision"]), ("reviews", ["reviewRequests"]),
                            ("reviews", ["latestOpinionatedReviews"]), ("reviews", ["dismissed"]),
                            ("review threads", ["reviewThreads"]), ("dependencies", ["closingIssuesReferences"]),
                            ("progress", ["progress"]), ("checks", ["commits"]), ("checks", commit + ["status"]),
                            ("checks", commit + ["checkSuites"])):
            with self.subTest(path=path):
                raw = pull(1)
                node = raw
                for step in path[:-1]:
                    node = node[step]
                node[path[-1]] = None
                result = report(page(raw, errors=[{"path": base + path, "message": "refused"}]))
                self.assertEqual([topic], list(result["unknown"][0]["unknown"]))

    def sweep(self, change, may_be_null=()):
        """Damage each field in turn. The change gains a gap or its list does, and the next one is unharmed."""
        full = pull(1, assignees=listing({"login": "worker"}), threads=[thread("worker")], requested=at(9, 1),
                    base="part", parents=[{"number": 9, "state": "OPEN"}], withdrawn=[("APPROVED", "old")],
                    closes=[issue(8, blocked_by=[linked(7)], blocking=[linked(6)])],
                    moved=[("ReopenedEvent", at(9, 1))],
                    statuses=[{"context": "build", "state": "SUCCESS", "createdAt": at(9, 2)}],
                    mergeQueueEntry={"enqueuedAt": at(9, 5)}, autoMergeRequest={"enabledAt": at(9, 5)})
        for number, status in ((1, "COMPLETED"), (2, "IN_PROGRESS")):
            extra = suite(run(20 + number), workflow=None, app="app-%d" % number, status=status)
            full["commits"]["nodes"][0]["commit"]["checkSuites"]["nodes"].append(extra)
        self.assertEqual({}, row(full, pull(9))["unknown"])

        def paths(node, prefix=()):
            for key, value in node.items() if isinstance(node, dict) else enumerate(node):
                yield prefix + (key,)
                if isinstance(value, (dict, list)):
                    yield from paths(value, prefix + (key,))

        dropped = set()
        for path in paths(full):
            raw = copy.deepcopy(full)
            node = raw
            for step in path[:-1]:
                node = node[step]
            errors = change(node, path)
            with self.subTest(path=path):
                result = report(page(raw, pull(2), pull(9), errors=errors))
                self.assertEqual("awaiting_merge", by_pull(result)["demo/app#2"]["category"])
                found = by_pull(result).get("demo/app#1")
                if not found:
                    dropped.add(path[0])
                    self.assertEqual(["demo/app"], result["incomplete_lists"])
                elif path[-1] not in may_be_null:
                    self.assertTrue(found["unknown"])
        self.assertEqual({"number", "state", "isDraft", "createdAt", "headRefOid", "baseRefName"}, dropped)

    def test_refusing_any_single_field_is_never_silent(self):
        def refuse(node, path):
            node[path[-1]] = None
            return [{"path": ["repository", "pullRequests", "nodes", 0, *path]}]
        self.sweep(refuse)

    def test_leaving_out_any_single_field_is_never_silent(self):
        def leave_out(node, path):
            if isinstance(node, list):
                node[path[-1]] = {}
            else:
                del node[path[-1]]
        self.sweep(leave_out)

    def test_an_unexpected_null_is_never_silent(self):
        def blank(node, path):
            node[path[-1]] = None
        self.sweep(blank, may_be_null=("reviewDecision", "mergeQueueEntry", "autoMergeRequest", "author", "baseRef", "app",
                                       "review", "commit", "status", "conclusion", "startedAt", "completedAt",
                                       "workflowRun"))

    def test_a_damaged_entry_does_not_cost_the_others(self):
        for damage in ({"createdAt": "yesterday"}, {"headRefOid": 7}, {"number": "one"}, {"state": None}):
            result = report(page(dict(pull(1), **damage), pull(2)))
            self.assertEqual((["demo/app#2"], ["demo/app"]), (list(by_pull(result)), result["incomplete_lists"]))
        result = report(page(dict(pull(1), state=None), pull(2), total=1))  # The total may lag behind the list.
        self.assertEqual(["demo/app"], result["incomplete_lists"])
        with self.assertRaisesRegex(ValueError, "no readable"):
            report(page(pull(1, headRefOid=None)))

    def test_a_field_the_export_lacks_is_unknown(self):
        for field, topic in TOPICS.items():
            with self.subTest(field=field):
                raw = pull(1)
                del raw[field]
                self.assertIn(topic, row(raw)["unknown"])

    def test_refused_author_leaves_ownership_unknown_but_a_deleted_one_does_not(self):
        raw = pull(1, author=None, mergeStateStatus="BEHIND")
        self.assertEqual("missing_owner", row(raw)["category"])
        undated = pull(1)
        undated["commits"]["nodes"][0]["commit"]["committedDate"] = None
        self.assertEqual(["progress"], list(row(undated)["unknown"]))
        path = ["repository", "pullRequests", "nodes", 0, "author"]
        found = report(page(copy.deepcopy(raw), errors=[{"path": path}]))["actionable"][0]
        self.assertEqual(("behind_base", ["ownership"]), (found["category"], list(found["unknown"])))

    def test_incomplete_pull_request_list_is_reported(self):
        for result in (report(page(pull(1), more=True)), report(page(pull(1), total=2))):
            self.assertEqual(["demo/app"], result["incomplete_lists"])
            self.assertIn("INCOMPLETE", render(result, 5))

    def test_progress_ignores_repeats_and_future_clocks(self):
        found = row(pull(1, committed=at(20, 0), suites=[suite(
            run(1, conclusion="FAILURE"), run(2, conclusion="FAILURE", start=at(9, 8), end=at(9, 9)))]))
        self.assertEqual("2026-02-09T03:00:00Z", found["last_progress"]["at"])
        found = row(pull(1, moved=[("ReadyForReviewEvent", at(9, 20))]))
        self.assertEqual({"at": "2026-02-09T20:00:00Z", "event": "marked ready for review"}, found["last_progress"])

    def test_check_names_cannot_control_the_terminal(self):
        text = render(report(page(pull(1, suites=[suite(run(1, name="a\x1b[2J\nb", conclusion="FAILURE"))]))), 5)
        self.assertNotIn("\x1b", text)
        self.assertIn('"a\\u001b[2J\\nb"', text)

    def test_logins_never_reach_the_output(self):
        text = json.dumps(report(*sample()))
        for login in ('"author"', "updates"):
            self.assertNotIn(login, text.replace('"owner": "author"', ""))

    def test_unusable_input_is_rejected(self):
        for pages in ([], [{"data": {"repository": None}}], [{"data": None, "errors": [{"message": "bad"}]}], [{"x": 1}]):
            with self.subTest(pages=pages), self.assertRaises(ValueError):
                report(*pages)
        with self.assertRaisesRegex(ValueError, "earlier"):
            report(page(pull(1)), as_of="2026-02-01T00:00:00Z")
        with self.assertRaisesRegex(ValueError, "earlier"):
            report(page(pull(1, threads=[thread(created=at(10, 13))])))

    def test_command_matches_the_documented_output(self):
        command = [sys.executable, str(HERE / "stalled.py"), str(SAMPLE), "--as-of", AS_OF]
        with tempfile.TemporaryDirectory() as home:  # Nothing may depend on, or touch, a real home.
            def shown(*options):
                return subprocess.run(command + list(options), capture_output=True, text=True, check=True,
                                      env={"HOME": home, "PYTHONDONTWRITEBYTECODE": "1"}).stdout

            self.assertEqual((HERE / "fixtures" / "expected.txt").read_text(encoding="utf-8"), shown("--top", "10"))
            self.assertIn("... and 2 more", shown())
            self.assertEqual("recommendation only", json.loads(shown("--json"))["mode"])
            self.assertEqual([], list(Path(home).iterdir()))

    def test_query_only_reads(self):
        text = (HERE / "export.graphql").read_text(encoding="utf-8")
        self.assertNotIn("mutation", text)
        for field in ("title", "body", "bodyText", "url"):
            self.assertNotIn(field, text.split("\n", 1)[1].split())


if __name__ == "__main__":
    unittest.main()
