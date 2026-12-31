import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from metrics.check_pressure.annotations import report, unique_fields
from metrics.check_pressure.post_repair import MAIN_NOTE, PASS_NOTE, STEPS, classify


FIXTURES = Path(__file__).parent / "fixtures"
SNAPSHOT, REPAIR = FIXTURES / "post_repair_checks.json", FIXTURES / "post_repair.json"


MALFORMED = (ValueError, KeyError, AttributeError, TypeError)  # The CLI maps these to exit 2.


def sha(pair):
    return pair * 20


class PostRepairTests(unittest.TestCase):
    def setUp(self):
        self.data, self.evidence = (
            json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
            for path in (SNAPSHOT, REPAIR))
        self.jobs = {row["job_id"]: row for row in self.data["checks"]}

    def rows(self):
        return {row["pr"]: row for row in classify(self.data, self.evidence)["prs"]}

    def outcome(self, pr):
        row = self.rows()[pr]
        return row["state"], row["next_step"]["action"]

    def observation(self, pr, job):
        check, = self.rows()[pr]["checks"]
        return next(o for o in check["observations"] if o["job_id"] == job)

    def test_stale_recurrence_changed_test_corrected_merge_missing_parent_and_rebase(self):
        result = classify(self.data, self.evidence)
        self.assertEqual(
            {row["pr"]: (row["state"], row["next_step"]["action"], row["next_step"]["job_id"])
             for row in result["prs"]},
            {1: ("pre_fix_head", "update_then_verify", 12),
             2: ("failing_descendant", "investigate_recurrence", 21),
             3: ("failing_descendant", "compare_changed_test", 31),
             4: ("cleared", "none", 42),
             5: ("unknown_ancestry", "collect_parents", 51),
             6: ("cleared", "none", 62)})
        notes = {2: MAIN_NOTE["passed"], 4: PASS_NOTE["contains"], 6: PASS_NOTE["contains"]}
        for row in result["prs"]:
            self.assertEqual(row["next_step"]["detail"],
                             STEPS[row["next_step"]["action"]] + notes.get(row["pr"], ""))
        self.assertEqual(result["coverage"]["states"], dict(
            failing_descendant=2, unknown_ancestry=1, pre_fix_head=1, no_current_result=0,
            cleared=2))
        self.assertEqual(result["coverage"]["affected_prs"], 6)
        # The #459 report alone is complete and still counts all five failing heads.
        self.assertTrue(result["coverage"]["assertion_report"]["complete"])
        self.assertEqual(report(self.data)["observed_matches"][0]["current_prs"], [1, 2, 3, 4, 5])
        self.assertFalse(result["coverage"]["complete"])
        self.assertEqual([(g["pr"], g["reason"], g["commits"]) for g in result["gaps"]],
                         [(5, "missing parents", [sha("55"), sha("c5")])])
        self.assertEqual(result["unmapped_prs"], [])
        saved, = result["repair"]["main_checks"]
        self.assertEqual((saved["tree"], saved["main_push"], saved["job_id"]),
                         ("contains", True, 91))

        stale = self.observation(1, 12)
        self.assertEqual((stale["checkout"], stale["tree"], stale["test"], stale["run_attempt"]),
                         ("merge", "lacks", "prior", 2))
        self.assertFalse(self.observation(1, 11)["decides"])
        self.assertEqual(self.rows()[1]["matched_jobs"], 2)
        corrected = self.rows()[4]["checks"][0]["observations"]
        self.assertEqual([(o["job_id"], o["kind"], o["tree"], o["decides"]) for o in corrected],
                         [(41, "failing", "lacks", False), (42, "passed", "contains", True)])
        self.data["checks"].reverse()
        self.assertEqual(classify(self.data, self.evidence), result)

    def test_main_pass_never_clears_a_pr_and_gates_only_the_stale_step(self):
        expected = {pr: row["state"] for pr, row in self.rows().items()}
        main = self.evidence["main_checks"][0]
        variants = dict(
            not_saved=[],
            failed=[dict(main, checkRun=dict(main["checkRun"], conclusion="FAILURE"))],
            before_repair=[dict(main, tested_revision=sha("a0"))],
            unknown_tree=[dict(main, tested_revision=sha("c5"))],
            no_checkout=[{k: v for k, v in main.items() if k != "tested_revision"}],
            failed_rerun=[main, dict(main, job_id=92, run_attempt=2,
                                     checkRun=dict(main["checkRun"], conclusion="FAILURE"))],
            passed_rerun=[dict(main, checkRun=dict(main["checkRun"], conclusion="FAILURE")),
                          dict(main, job_id=92, run_attempt=2)],
            later_failure=[main, dict(main, job_id=92, run_id=901, tested_revision=sha("a2"),
                                      checkRun=dict(main["checkRun"], conclusion="FAILURE"))],
            pull_request=[dict(main, event="pull_request")],
            other_branch=[dict(main, ref="refs/heads/release")],
            no_event=[{k: v for k, v in main.items() if k not in ("event", "ref")}],
            other_name=[dict(main, checkRun=dict(main["checkRun"], name="web B"))])
        for name, rows in variants.items():
            with self.subTest(main=name):
                self.evidence["main_checks"] = rows
                result = classify(self.data, self.evidence)
                self.assertEqual({row["pr"]: row["state"] for row in result["prs"]}, expected)
                self.assertEqual(self.outcome(1), ("pre_fix_head", "confirm_repair_on_main"))
                missing = name in ("not_saved", "other_name")
                status = "not_saved" if missing else "not_passed"
                self.assertEqual(result["prs"][0]["checks"][0]["main"], status)
                # The recurrence step never points at a main pass that was not saved.
                recurrence = result["prs"][1]["next_step"]
                self.assertEqual(recurrence["detail"],
                                 STEPS["investigate_recurrence"] + MAIN_NOTE[status])
                self.assertNotIn("passed on a tree", recurrence["detail"])
                self.assertEqual(len(result["repair"]["main_checks"]), len(rows))
                self.assertIn(dict(name="web", reason="no saved main result" if missing
                                   else "main result not passed"), result["gaps"])
        self.evidence["main_checks"] = [main, dict(main, job_id=92, run_id=901,
                                                   tested_revision=sha("a2"))]
        self.assertEqual(self.outcome(1), ("pre_fix_head", "update_then_verify"))
        # An unplaced main failure may have tested the repair, so it withholds the pass.
        unplaced = dict(main, job_id=92, run_id=901, tested_revision=sha("c5"))
        failed = dict(unplaced, checkRun=dict(main["checkRun"], conclusion="FAILURE"))
        for extra, status in ((failed, "not_passed"), (unplaced, "passed")):
            self.evidence["main_checks"] = [main, extra]
            result = classify(self.data, self.evidence)
            self.assertEqual(result["prs"][0]["checks"][0]["main"], status)
            self.assertEqual([(g["job_id"], g["commits"]) for g in result["gaps"]
                              if g["reason"] == "unplaced main result"], [(92, [sha("c5")])])
        # A saved second attempt without the first leaves the main evidence incomplete.
        self.evidence["main_checks"] = [dict(main, run_attempt=2)]
        result = classify(self.data, self.evidence)
        self.assertIn(dict(run_id=900, reason="missing main attempt"), result["gaps"])
        self.assertEqual(result["prs"][0]["checks"][0]["main"], "passed")

    def test_missing_parent_is_unknown_while_a_closed_walk_is_negative(self):
        parents = self.evidence["parents"]
        removed = parents.pop(sha("11"))
        self.assertEqual(self.outcome(1), ("unknown_ancestry", "collect_parents"))
        self.assertEqual(self.observation(1, 12)["missing_parents"], [sha("11")])
        step = self.rows()[1]["next_step"]
        self.assertEqual((step["checkout"], step["missing_parents"]), ("merge", [sha("11")]))
        parents[sha("11")] = []  # An explicit root commit ends the walk.
        self.assertEqual(self.outcome(1), ("pre_fix_head", "update_then_verify"))
        parents[sha("11")] = [sha("9f")]
        self.assertEqual(self.observation(1, 12)["missing_parents"], [sha("9f")])
        parents[sha("a0")] = [sha("9f")]  # Now the fork point is a known ancestor of the repair.
        self.assertEqual(self.observation(1, 12)["tree"], "lacks")
        parents[sha("11")] = removed

        self.data["parents"].pop(sha("1e"))
        result = classify(self.data, self.evidence)
        self.assertEqual(self.outcome(1), ("unknown_ancestry", "collect_parents"))
        stale = self.observation(1, 12)
        self.assertEqual((stale["checkout"], stale["tree"], stale["missing_parents"]),
                         ("unverified", "unknown", []))
        self.assertEqual([g["job_id"] for g in result["gaps"]
                          if g["reason"] == "unverified checkout"], [11, 12])
        # A stale base parent cannot hide a head that merged the repair itself. The file
        # still equals the pre-repair version there, so the head undid the repaired test.
        self.data["parents"][sha("1e")] = [sha("a0"), sha("11")]
        parents[sha("11")] = [sha("a0"), sha("a1")]
        self.assertEqual(self.outcome(1), ("failing_descendant", "compare_changed_test"))

    def test_corrected_merge_clears_only_by_a_strictly_later_pass_of_the_pr(self):
        passed = self.jobs[42]["checkRun"]
        passed["completedAt"] = "2025-03-01T00:09:00Z"  # The stale failure came after it.
        self.assertEqual(self.outcome(4), ("pre_fix_head", "update_then_verify"))
        for when in ("2025-03-01T00:10:00Z", "unknown", None):
            with self.subTest(completed=when):
                # A corrected checkout exists already, so no further update is proposed.
                passed["completedAt"] = when
                row = self.rows()[4]
                step = row["next_step"]
                self.assertEqual((row["state"], step["action"], step["job_id"]),
                                 ("pre_fix_head", "order_results", 42))
        passed["completedAt"] = "2025-03-01T01:11:00+01:00"
        self.assertEqual(self.outcome(4), ("cleared", "none"))

        passed.update(conclusion=None, completedAt=None)
        row = self.rows()[4]
        self.assertEqual((row["state"], row["next_step"]["action"], row["next_step"]["job_id"]),
                         ("pre_fix_head", "await_current_checks", 42))
        self.jobs[42]["tested_revision"] = sha("4e")
        self.jobs[42]["base_sha"] = sha("a0")
        self.assertEqual(self.outcome(4), ("pre_fix_head", "update_then_verify"))

        self.jobs[42].update(tested_revision=sha("4f"), base_sha=sha("a2"))
        passed.update(self.jobs[41]["checkRun"], completedAt="2025-03-01T00:40:00Z")
        self.assertEqual(self.outcome(4), ("failing_descendant", "investigate_recurrence"))
        self.assertEqual(self.observation(4, 42)["test"], "unknown")
        self.assertIn("unknown file identity",
                      [g["reason"] for g in classify(self.data, self.evidence)["gaps"]])
        # A later pass of the stale merge says nothing about a failure seen with the repair.
        self.jobs[41]["checkRun"] = dict(name="web", conclusion="SUCCESS",
                                         completedAt="2025-03-01T00:59:00Z")
        self.assertEqual(self.outcome(4), ("failing_descendant", "investigate_recurrence"))
        self.assertEqual([(o["job_id"], o["tree"], o["decides"])
                          for o in self.rows()[4]["checks"][0]["observations"]],
                         [(41, "lacks", True), (42, "contains", True)])
        self.jobs[41]["checkRun"] = dict(self.jobs[42]["checkRun"],
                                         completedAt="2025-03-01T00:10:00Z")
        # Nor does a passing rerun of that run whose own checkout lacks the repair.
        rerun = dict(self.jobs[42], job_id=43, run_attempt=2, tested_revision=sha("44"),
                     checkRun=dict(name="web", conclusion="SUCCESS",
                                   completedAt="2025-03-01T00:59:00Z"))
        self.data["checks"].append(rerun)
        result = classify(self.data, self.evidence)
        self.assertEqual(self.outcome(4), ("failing_descendant", "investigate_recurrence"))
        self.assertEqual([(o["job_id"], o["tree"], o["state"], o["decides"])
                          for o in result["prs"][3]["checks"][0]["observations"]],
                         [(41, "lacks", "pre_fix_head", False),
                          (42, "contains", "failing_descendant", True),
                          (43, "lacks", "cleared", True)])
        self.assertIn(dict(pr=4, name="web", reason="several deciding results"), result["gaps"])
        rerun.update(tested_revision=sha("4f"))  # The same rerun on the repaired merge clears.
        self.assertEqual(self.outcome(4), ("cleared", "none"))

    def test_equal_completion_times_call_for_a_later_result(self):
        for when in ("2025-03-01T00:10:00Z", "2025-03-01T01:10:00+01:00"):
            with self.subTest(completed=when):
                self.jobs[42]["checkRun"]["completedAt"] = when
                step = self.rows()[4]["next_step"]
                self.assertEqual(step["action"], "order_results")
                self.assertNotIn("Save the completion times", step["detail"])
                self.assertIn("later verified result", step["detail"])
                self.assertIn("Do not rerun the stale checkout", step["detail"])

    def test_record_without_a_conclusion_is_neither_pending_nor_a_replacement(self):
        check = self.jobs[42]["checkRun"]
        del check["conclusion"]
        for change in (dict(), dict(conclusion=None), dict(conclusion=""), dict(conclusion=7),
                       dict(conclusion="QUEUED"), dict(conclusion="success")):
            with self.subTest(change=change):
                check.update(change)
                row = self.rows()[4]
                # The corrected merge has no usable result yet, so that is collected first.
                step = row["next_step"]
                self.assertEqual((row["state"], step["action"], step["job_id"]),
                                 ("pre_fix_head", "collect_result", 42))
                self.assertEqual([(o["job_id"], o["kind"], o["decides"])
                                  for o in row["checks"][0]["observations"]],
                                 [(41, "failing", True), (42, "unknown", True)])
        # A later run that finished without a verdict replaces nothing either.
        for conclusion in ("CANCELLED", "TIMED_OUT", "SKIPPED", "NEUTRAL", "STALE"):
            check.update(conclusion=conclusion)
            row = self.rows()[4]
            self.assertEqual((row["state"], row["next_step"]["action"], row["next_step"]["job_id"]),
                             ("pre_fix_head", "inspect_latest_result", 42))
            self.assertEqual([(o["kind"], o["decides"]) for o in row["checks"][0]["observations"]],
                             [("failing", True), ("other", True)])
        # The same record on the stale merge leaves the update as the next step.
        self.jobs[42].update(tested_revision=sha("4e"), base_sha=sha("a0"))
        self.assertEqual(self.outcome(4), ("pre_fix_head", "update_then_verify"))
        self.jobs[42].update(tested_revision=sha("4f"), base_sha=sha("a2"))
        # A later failure without the assertion is a verdict, as in the ranking.
        check.update(conclusion="FAILURE")
        self.assertEqual(self.outcome(4), ("no_current_result", "inspect_latest_result"))
        check.update(conclusion="QUEUED")
        self.data["checks"].remove(self.jobs[41])
        self.data["checks"].append(dict(self.jobs[41], head_sha=sha("40"), run_id=400,
                                        tested_revision=sha("40")))
        row = self.rows()[4]
        self.assertEqual((row["state"], row["next_step"]["action"], row["next_step"]["detail"]),
                         ("no_current_result", "collect_result", STEPS["collect_result"]))

    def test_pass_on_an_unverified_checkout_neither_clears_nor_supersedes(self):
        # The saved pass for the rebased head actually tested the previous head.
        self.jobs[62]["tested_revision"] = sha("60")
        row = self.rows()[6]
        self.assertEqual((row["state"], row["next_step"]["action"], row["next_step"]["job_id"]),
                         ("unknown_ancestry", "collect_parents", 62))
        seen = self.observation(6, 62)
        self.assertEqual((seen["kind"], seen["checkout"], seen["tree"]),
                         ("passed", "unverified", "unknown"))

        # A passing merge without saved parents cannot hide the stale failure before it.
        del self.data["parents"][sha("4f")]
        result = classify(self.data, self.evidence)
        row = result["prs"][3]
        self.assertEqual((row["state"], row["next_step"]["action"], row["next_step"]["job_id"]),
                         ("unknown_ancestry", "collect_parents", 42))
        self.assertEqual([(o["job_id"], o["state"], o["decides"])
                          for o in row["checks"][0]["observations"]],
                         [(41, "pre_fix_head", True), (42, "unknown_ancestry", True)])
        self.assertIn((42, "unverified checkout"),
                      [(g.get("job_id"), g["reason"]) for g in result["gaps"]])
        # A verified pass whose ancestry is unsaved is still the PR's own result.
        self.data["parents"][sha("4f")] = [sha("c5"), sha("44")]
        self.jobs[42]["base_sha"] = sha("c5")
        result = classify(dict(self.data, checks=[self.jobs[41], self.jobs[42]],
                               heads=[self.data["heads"][3]]), self.evidence)
        row, = result["prs"]
        self.assertEqual((row["state"], row["next_step"]["detail"]),
                         ("cleared", STEPS["none"] + PASS_NOTE["unknown"]))
        # The pass is the PR's own, yet its unplaced tree keeps coverage incomplete.
        self.assertFalse(result["coverage"]["complete"])
        self.assertEqual([(g["job_id"], g["reason"], g["commits"]) for g in result["gaps"]],
                         [(42, "missing parents", [sha("c5")])])

    def test_unverified_rerun_keeps_the_last_verified_attempt_of_its_run(self):
        rerun = dict(self.jobs[21], job_id=22, run_attempt=2,
                     checkRun=dict(name="web", conclusion="SUCCESS",
                                   completedAt="2025-03-01T00:58:00Z"))
        del rerun["tested_revision"]
        self.data["checks"].append(rerun)
        row = self.rows()[2]
        self.assertEqual((row["state"], row["next_step"]["action"], row["next_step"]["job_id"]),
                         ("failing_descendant", "investigate_recurrence", 21))
        self.assertEqual([(o["job_id"], o["checkout"], o["state"], o["decides"])
                          for o in row["checks"][0]["observations"]],
                         [(21, "head", "failing_descendant", True),
                          (22, "unverified", "unknown_ancestry", True)])
        # With its checkout saved, the same rerun is the latest result of that run.
        rerun["tested_revision"] = sha("22")
        self.assertEqual(self.outcome(2), ("cleared", "none"))
        self.assertEqual([(o["job_id"], o["decides"])
                          for o in self.rows()[2]["checks"][0]["observations"]],
                         [(21, False), (22, True)])
        # An unverified failing rerun leaves an earlier verified pass in view, and that
        # earlier attempt never sets the rerun aside, whatever their recorded times.
        first = self.jobs[21]
        first["checkRun"], rerun["checkRun"] = rerun["checkRun"], first["checkRun"]
        rerun["tested_revision"] = sha("60")
        for early, late in ((first, rerun), (rerun, first)):
            early["checkRun"]["completedAt"] = "2025-03-01T00:45:00Z"
            late["checkRun"]["completedAt"] = "2025-03-01T00:58:00Z"
            self.assertEqual(self.outcome(2), ("unknown_ancestry", "collect_parents"))
            self.assertEqual([(o["job_id"], o["state"], o["decides"])
                              for o in self.rows()[2]["checks"][0]["observations"]],
                             [(21, "cleared", True), (22, "unknown_ancestry", True)])

    def run_on(self, merge, job, run, minute, conclusion="FAILURE", attempt=1, line=357):
        """Another result for PR 4 on its stale (4e) or corrected (4f) merge checkout."""
        node, = self.jobs[41]["checkRun"]["annotations"]["nodes"]
        check = dict(name="web", conclusion=conclusion,
                     completedAt=f"2025-03-01T00:{minute:02d}:00Z")
        if conclusion == "FAILURE":
            moved = dict(node, location={"start": {"line": line, "column": 5}})
            check["annotations"] = dict(totalCount=1, nodes=[moved])
        row = dict(self.jobs[41], job_id=job, run_id=run, run_attempt=attempt, checkRun=check,
                   tested_revision=sha(merge), base_sha=sha("a0" if merge == "4e" else "a2"))
        self.data["checks"].append(row)

    def decided(self, pr=4):
        row = self.rows()[pr]
        return row["state"], row["next_step"]["action"], [
            (o["job_id"], o["decides"]) for o in row["checks"][0]["observations"]]

    def test_later_failure_without_head_identity_prevents_clearance(self):
        self.run_on("4f", 43, 403, 50)
        failure = self.data["checks"][-1]
        del failure["head_sha"]
        for fields in ({}, dict(head_sha=None), dict(head_sha="0" * 40)):
            with self.subTest(fields=fields):
                failure.update(fields)
                self.assertEqual(self.decided(), ("unknown_ancestry", "collect_parents",
                                                  [(41, False), (42, True), (43, True)]))
                step = self.rows()[4]["next_step"]
                self.assertEqual((step["job_id"], step["checkout"]), (43, "unverified"))
                self.assertIn("head SHA", step["detail"])
        # A known previous head is excluded. A confirmed current head proves recurrence.
        failure["head_sha"] = sha("40")
        self.assertEqual(self.outcome(4), ("cleared", "none"))
        failure["head_sha"] = sha("44")
        self.assertEqual(self.outcome(4), ("failing_descendant", "investigate_recurrence"))

    def test_unidentified_check_cannot_be_assumed_to_be_pending_on_this_head(self):
        del self.jobs[42]["head_sha"]
        self.jobs[42]["checkRun"].update(conclusion=None, completedAt=None)
        self.assertEqual(self.outcome(4), ("unknown_ancestry", "collect_parents"))
        self.assertEqual(self.rows()[4]["next_step"]["job_id"], 42)

    def test_recurrence_survives_a_chain_through_another_failure_to_a_stale_pass(self):
        self.data["checks"] = [row for row in self.data["checks"] if row["pr"] != 4]
        self.run_on("4f", 42, 402, 40)
        self.run_on("4f", 43, 403, 45, line=360)
        self.run_on("4e", 44, 404, 50, "SUCCESS")
        # Job 43 answers the recurrence on a repaired tree, and the stale pass cannot answer 43.
        self.assertEqual(self.decided(), ("no_current_result", "inspect_latest_result",
                                          [(42, False), (43, True), (44, True)]))
        self.assertIn(dict(pr=4, name="web", reason="several deciding results"),
                      classify(self.data, self.evidence)["gaps"])
        self.data["checks"].pop()
        self.run_on("4f", 44, 404, 50, "SUCCESS")  # Only a pass on a repaired tree clears.
        self.assertEqual(self.decided(), ("cleared", "none",
                                          [(42, False), (43, False), (44, True)]))

    def test_contradictory_attempt_order_and_times_leave_every_result_deciding(self):
        # Attempt 2 replaces attempt 1, which by time replaces run 403, which replaces attempt 2.
        self.data["checks"] = [row for row in self.data["checks"] if row["pr"] != 4]
        self.run_on("4f", 42, 402, 50)
        self.run_on("4f", 43, 402, 20, attempt=2)
        self.run_on("4f", 44, 403, 30)
        self.run_on("4e", 45, 404, 55, "SUCCESS")
        result = classify(self.data, self.evidence)
        self.assertEqual(self.decided(), ("failing_descendant", "investigate_recurrence",
                                          [(42, True), (43, True), (44, True), (45, True)]))
        self.assertIn(dict(pr=4, name="web", reason="contradictory attempt order"), result["gaps"])
        self.assertFalse(result["coverage"]["complete"])
        # With consistent times the later attempt simply replaces the earlier one.
        self.data["checks"] = [row for row in self.data["checks"] if row["job_id"] != 43]
        self.run_on("4f", 43, 402, 52, attempt=2)
        self.assertEqual(self.decided(), ("failing_descendant", "investigate_recurrence",
                                          [(42, False), (43, True), (44, False), (45, True)]))
        # The same contradiction over the whole of PR 1 also leaves all of it deciding.
        self.jobs[12]["checkRun"]["completedAt"] = "2025-03-01T00:20:00Z"
        self.jobs[11]["checkRun"]["completedAt"] = "2025-03-01T00:50:00Z"
        self.data["checks"].append(dict(self.jobs[11], job_id=13, run_id=102, checkRun=dict(
            name="web", conclusion="SUCCESS", completedAt="2025-03-01T00:30:00Z")))
        self.assertEqual(self.decided(1), ("pre_fix_head", "update_then_verify",
                                           [(11, True), (12, True), (13, True)]))

    def test_rerun_of_the_unchanged_checkout_keeps_or_clears_by_its_own_result(self):
        self.assertEqual(self.observation(1, 12)["completed_at"], "2025-03-01T00:50:00+00:00")
        self.jobs[12]["checkRun"] = dict(name="web", conclusion="SUCCESS",
                                         completedAt="2025-03-01T00:50:00Z")
        row = self.rows()[1]
        self.assertEqual((row["state"], row["next_step"]["detail"]),
                         ("cleared", STEPS["none"] + PASS_NOTE["lacks"]))
        self.assertEqual(self.observation(1, 12)["tree"], "lacks")
        # A rerun of the stale merge that is still pending leaves the stale failure standing.
        self.jobs[12]["checkRun"].update(conclusion=None, completedAt=None)
        self.assertEqual(self.outcome(1), ("pre_fix_head", "update_then_verify"))
        self.assertEqual([(o["job_id"], o["kind"], o["decides"])
                          for o in self.rows()[1]["checks"][0]["observations"]],
                         [(11, "failing", True), (12, "pending", True)])
        self.assertIn(dict(pr=1, name="web", reason="several deciding results"),
                      classify(self.data, self.evidence)["gaps"])

    def test_rebased_head_needs_its_own_result(self):
        new = self.jobs[62]
        self.assertEqual(self.rows()[6]["matched_jobs"], 1)
        failed = dict(self.jobs[61]["checkRun"], completedAt="2025-03-01T00:48:00Z")
        new["checkRun"] = failed
        self.assertEqual(self.outcome(6), ("failing_descendant", "investigate_recurrence"))

        node, = failed["annotations"]["nodes"]
        moved = dict(node, location={"start": {"line": 360, "column": 5}})
        new["checkRun"] = dict(failed, annotations=dict(totalCount=1, nodes=[moved]))
        self.assertEqual(self.outcome(6), ("no_current_result", "inspect_latest_result"))
        self.assertEqual(self.observation(6, 62)["same_file_failures"], [dict(
            line=360, column=5, normalized_failure="expect(region).toBeEmptyDOMElement()")])

        for conclusion in ("TIMED_OUT", "CANCELLED", "SKIPPED", "NEUTRAL"):
            new["checkRun"] = dict(name="web", conclusion=conclusion)
            self.assertEqual(self.outcome(6), ("no_current_result", "inspect_latest_result"))
        new["checkRun"] = dict(name="web", conclusion=None)
        self.assertEqual(self.outcome(6), ("no_current_result", "await_current_checks"))
        new["checkRun"] = dict(name="other job", conclusion="SUCCESS")
        self.assertEqual(self.outcome(6), ("no_current_result", "find_current_check"))

        self.data["checks"].remove(new)
        result = classify(self.data, self.evidence)
        row = result["prs"][-1]
        self.assertEqual((row["state"], row["next_step"]),
                         ("no_current_result", dict(action="find_current_check",
                                                    detail=STEPS["find_current_check"])))
        self.assertNotIn("outstanding", row["next_step"]["detail"])
        self.assertEqual([g["reason"] for g in result["gaps"] if g.get("pr") == 6],
                         ["no checks on current head", "no result on current head"])

    def test_file_identity_separates_recurrence_changed_reverted_and_unknown(self):
        blobs, fix = self.evidence["tested_blobs"], self.evidence["repair"]
        cases = [(sha("b1"), "repaired", "investigate_recurrence"),
                 (sha("b3"), "changed", "compare_changed_test"),
                 (sha("b0"), "prior", "compare_changed_test"),
                 (None, "unknown", "investigate_recurrence")]
        for blob, identity, action in cases:
            with self.subTest(identity=identity):
                blobs[sha("33")] = blob
                if blob is None:
                    del blobs[sha("33")]
                self.assertEqual(self.outcome(3), ("failing_descendant", action))
                self.assertEqual(self.observation(3, 31)["test"], identity)
                reasons = [g["reason"] for g in classify(self.data, self.evidence)["gaps"]
                           if g.get("pr") == 3]
                self.assertEqual(reasons, ["unknown file identity"] if blob is None else [])

        blobs[sha("33")] = sha("b3")
        del fix["prior_blob"]
        self.assertEqual(self.observation(3, 31)["test"], "changed")
        self.assertEqual(self.observation(1, 12)["test"], "unknown")  # Likely just the old file.
        fix["prior_blob"] = sha("b0")
        blobs[sha("1e")] = sha("b3")
        self.assertEqual(self.observation(1, 12)["test"], "changed")
        self.assertEqual(self.outcome(1), ("pre_fix_head", "update_then_verify"))
        del fix["fixed_blob"]
        self.assertEqual(self.observation(3, 31)["test"], "unknown")
        # The file saved at the repair commit itself is the repaired version.
        blobs[sha("a1")] = sha("b1")
        self.assertEqual(self.observation(3, 31)["test"], "changed")
        del blobs[sha("a1")]
        # A match with the old file proves no difference from an unsaved repaired file.
        blobs[sha("33")] = sha("b0")
        self.assertEqual(self.observation(3, 31)["test"], "unknown")
        self.assertEqual(self.outcome(3), ("failing_descendant", "investigate_recurrence"))
        # A head that is the repair commit needs no entry of its own.
        fix["fixed_blob"] = sha("b1")
        del blobs[sha("22")]
        self.data["heads"][1]["head_sha"] = sha("a1")
        self.jobs[21].update(head_sha=sha("a1"), tested_revision=sha("a1"), base_sha=sha("a0"))
        self.assertEqual(self.observation(2, 21)["test"], "repaired")

    def test_no_match_is_negative_only_with_complete_coverage(self):
        self.evidence["repair"]["line"] = 358
        result = classify(self.data, self.evidence)
        self.assertEqual((result["prs"], result["gaps"], result["coverage"]["complete"]),
                         ([], [], True))
        self.data["complete"] = False
        result = classify(self.data, self.evidence)
        self.assertEqual((result["prs"], result["coverage"]["complete"]), ([], False))
        self.assertEqual(result["gaps"], [dict(reason="incomplete inventory")])

    def test_unmapped_pr_and_second_job_name_take_the_worst_state(self):
        self.data["heads"].pop(1)
        result = classify(self.data, self.evidence)
        self.assertEqual(result["unmapped_prs"], [2])
        self.assertNotIn(2, [row["pr"] for row in result["prs"]])

        check = self.jobs[42]["checkRun"]
        self.data["checks"].append(dict(self.jobs[41], job_id=43, checkRun=dict(
            self.jobs[41]["checkRun"], name="web B")))
        row = self.rows()[4]
        self.assertEqual([(c["name"], c["state"], c["main"]) for c in row["checks"]],
                         [("web", "cleared", "passed"), ("web B", "pre_fix_head", "not_saved")])
        self.assertEqual((row["state"], row["next_step"]["action"], row["next_step"]["job_id"]),
                         ("pre_fix_head", "confirm_repair_on_main", 43))
        self.data["checks"].append(dict(self.jobs[42], job_id=44,
                                        checkRun=dict(check, name="web B")))
        self.assertEqual(self.outcome(4), ("cleared", "none"))

    def test_reject_contradictory_or_malformed_evidence(self):
        good = json.dumps(self.evidence)
        main = self.evidence["main_checks"][0]
        changes = [
            lambda e: e.update(repository="other/widget"),
            lambda e: e["repair"].update(commit="0" * 40),
            lambda e: e["repair"].update(line=0),
            lambda e: e["repair"].update(path="../search.ts"),
            lambda e: e["repair"].update(normalized_failure="exit code 1"),
            lambda e: e["repair"].update(fixed_blob="b1"),
            lambda e: e.update(tested_blobs={sha("33"): "unknown"}),
            lambda e: e["tested_blobs"].update({sha("33"): "0" * 40}),
            lambda e: e["repair"].update(prior_blob="0" * 40),
            lambda e: e["tested_blobs"].update({sha("a1"): sha("b3")}),
            lambda e: e["tested_blobs"].update({sha("a0"): sha("b3")}),
            lambda e: e.update(parents=[]),
            lambda e: e["parents"].update({sha("a0"): [sha("a1")]}),
            lambda e: e["parents"].update({sha("a0"): [sha("a0")]}),
            lambda e: e["parents"].update({sha("a0"): [sha("9f"), sha("9f")]}),
            lambda e: e["parents"].update({sha("a0"): sha("9f")}),
            lambda e: e["parents"].update({sha("11"): [sha("9f")], sha("9f"): [sha("11")]}),
            lambda e: e["parents"].update({sha("9e"): [sha("9f")], sha("9f"): [sha("9d")],
                                           sha("9d"): [sha("9e")]}),
            lambda e: e["parents"].update({sha("1e"): [sha("a2"), sha("11")]}),
            lambda e: e.update(main_checks={}),
            lambda e: e["main_checks"].append(dict(main, run_id=901)),
            lambda e: e["main_checks"].append(dict(main, job_id=92)),
            lambda e: e["main_checks"].append(dict(main, job_id=0)),
            lambda e: e["main_checks"].append(dict(main, job_id=62, run_id=901)),
            lambda e: e["main_checks"].append(dict(main, job_id=92, run_id=602)),
            lambda e: e["main_checks"][0].update(repository="other/widget"),
            lambda e: e["main_checks"][0].update(tested_revision=sha("4f")),
            lambda e: e["repair"].update(commit=sha("4f")),
            # A PR merge is known by its checkout record and parents, whichever file has them.
            lambda e: (e["parents"].update({sha("4f"): self.data["parents"].pop(sha("4f"))}),
                       e["main_checks"][0].update(tested_revision=sha("4f"))),
            lambda e: e.pop("repair"),
        ]
        for index, change in enumerate(changes):
            with self.subTest(change=index), self.assertRaises(MALFORMED):
                evidence = json.loads(good)
                change(evidence)
                classify(self.data, evidence)
        evidence = json.loads(good)
        evidence["main_checks"][0]["repository"] = "sample/widget"
        self.assertEqual(classify(self.data, evidence)["coverage"]["affected_prs"], 6)
        # Ordinary ancestry may sit in the snapshot's parent map as well.
        self.data["parents"].setdefault(sha("4f"), [sha("a2"), sha("44")])
        expected = classify(self.data, self.evidence)
        self.data["parents"][sha("a1")] = [sha("a0")]
        self.assertEqual(classify(self.data, self.evidence), expected)
        del self.data["parents"][sha("a1")]
        # A result on main filed under a PR is rejected even when main_checks omits it.
        for event in ("push", "schedule", None):
            self.jobs[62].update(event=event, ref="refs/heads/main")
            with self.subTest(event=event), self.assertRaises(ValueError):
                classify(self.data, self.evidence)
        del self.jobs[62]["event"]
        with self.assertRaises(ValueError):
            classify(self.data, self.evidence)
        self.jobs[62].update(event="push", ref="refs/heads/topic")
        self.assertEqual(self.outcome(6), ("cleared", "none"))
        with self.assertRaises(MALFORMED):
            classify(dict(self.data, parents=[]), self.evidence)

    def test_cli_matches_library_reads_only_and_hides_input_on_error(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "repair.json"

            def run():
                return subprocess.run(
                    [sys.executable, "-m", "metrics.check_pressure.post_repair", str(SNAPSHOT),
                     str(path)], env=dict(os.environ, HOME=directory, PYTHONDONTWRITEBYTECODE="1"),
                    capture_output=True, text=True)

            path.write_text(json.dumps(self.evidence), encoding="utf-8")
            before = SNAPSHOT.read_bytes(), path.read_bytes()
            result = run()
            self.assertEqual(result.returncode, 0)
            self.assertEqual(json.loads(result.stdout), classify(self.data, self.evidence))
            self.assertEqual((SNAPSHOT.read_bytes(), path.read_bytes()), before)
            self.assertEqual(os.listdir(directory), ["repair.json"])
            # Each document is valid except for one repeated key with an identical value.
            good = json.dumps(self.evidence)
            for repeated in ('{"repository": "sample/widget", ' + good[1:],
                             good.replace('"line": 357,', '"line": 357, "line": 357,')):
                self.assertEqual(json.loads(repeated), self.evidence)
                path.write_text(repeated, encoding="utf-8")
                result = run()
                self.assertEqual((result.returncode, result.stdout), (2, ""))
            path.write_text('{"omit-this": 1}', encoding="utf-8")
            result = run()
            self.assertEqual((result.returncode, result.stdout), (2, ""))
            self.assertNotIn("omit-this", result.stderr)
