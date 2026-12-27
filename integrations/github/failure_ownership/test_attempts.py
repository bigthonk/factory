"""Offline replay of per-attempt text exports in an isolated home."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from integrations.github.failure_ownership import attempts, ownership


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
SITE = "https://github.com/example/site"


class AttemptTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        env = patch.dict(os.environ, HOME=temp.name, PYTHONNOUSERSITE="1")
        env.start()
        self.addCleanup(env.stop)
        self.directory = shutil.copytree(HERE / "example", self.home / "export")
        self.workflow = self.directory / "workflow.json"
        self.registry = self.directory / "tested-owners.json"
        self.data = ownership.read(self.workflow)
        self.owners = ownership.read(self.registry)
        self.jobs = self.data["jobs"]
        self.first, self.second = sorted(self.directory.glob("*.txt"))

    def report(self):
        return attempts.analyze(self.data, self.directory, self.owners)

    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "integrations.github.failure_ownership.attempts",
                               self.workflow, *args], cwd=ROOT, text=True, capture_output=True)

    def test_cli_two_back_matches_image_gate_and_later_success(self):
        result = self.cli(self.registry)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        report = json.loads(result.stdout)
        self.assertEqual((report["coverage"], report["shared_failure"]), ("complete", "observed"))
        self.assertFalse(report["required_checks_waived"])
        group, = report["candidates"]
        self.assertEqual(group["signature"]["line"], 24)
        timeline = report["chronology"]
        self.assertEqual((timeline["coverage"], timeline["failed_jobs"]), ("complete", 2))
        history, other = timeline["histories"]
        self.assertEqual((history["run_id"], other["run_id"]), (101, 102))
        self.assertEqual((history["first_failure_job_id"], history["latest_job_id"],
                          history["latest_outcome"]), (11, 20, "success"))
        first, latest = history["attempts"]
        self.assertEqual(first["first_assertion"], group["signature"])
        self.assertEqual(first["job_url"], f"{SITE}/actions/runs/101/job/11")
        self.assertEqual(latest["job_url"], f"{SITE}/actions/runs/101/job/20")
        self.assertEqual(group["tested_revisions"], ["a" * 40, "b" * 40])
        back = group["failed_jobs"]
        self.assertEqual([j["job_id"] for j in back], [11, 12])
        for job, original in zip(back, self.jobs):
            self.assertEqual(job["recommendation"], "attach_evidence")
            self.assertEqual(job["issue_url"], f"{SITE}/issues/1072")
            self.assertEqual(job["head_sha"], original["revision"])
            self.assertEqual(job["tested_revision"], original["tested_revision"])
            self.assertEqual(job["commit_url"], f"{SITE}/commit/{original['tested_revision']}")
            run = f"{SITE}/actions/runs/{original['run_id']}"
            self.assertEqual(job["job_url"], f"{run}/job/{original['job_id']}")
            self.assertEqual(job["attempt_url"], f"{run}/attempts/1")
        success, = back[0]["later_successes"]
        self.assertEqual(success["attempt_url"], f"{SITE}/actions/runs/101/attempts/2")
        image, = report["single_revision"]
        self.assertEqual(image["signature"]["line"], 38)
        local, = image["failed_jobs"]
        self.assertEqual((local["job_id"], local["reason"], local["owner"]), (11, "no_mapping", None))
        gate, = report["aggregate_failures"]
        self.assertEqual((gate["job_id"], gate["reason"]), (19, "aggregate_only"))
        self.assertNotIn("tested_revision", gate)
        self.jobs[2].update(log=self.first.read_text(encoding="utf-8"), log_complete=True)
        self.jobs.extend(self.jobs)
        self.jobs.reverse()
        self.assertEqual(self.report(), report)

    def test_routing_and_reruns_use_checkout_not_head(self):
        self.owners["mappings"][0]["revisions"] = ["e" * 40, "b" * 40]
        self.jobs[-1]["tested_revision"] = "e" * 40
        first, second = self.report()["candidates"][0]["failed_jobs"]
        self.assertEqual(first["reason"], "outside_reviewed_range")
        self.assertEqual(first["later_successes"], [])
        self.assertEqual(second["owner"], "example/site#1072")
        self.assertNotIn("issue_url", first)

    def test_chronology_uses_attempt_numbers_and_first_block_in_file_order(self):
        # Put the mobile failure first, ahead of the lexical signature order.
        back, image = self.first.read_bytes().split(b"2) ")
        self.first.write_bytes(b"2) " + image + back)
        self.jobs[0]["log_sha256"] = hashlib.sha256(self.first.read_bytes()).hexdigest()
        self.jobs.append(dict(self.jobs[-1], job_id=3, run_attempt=3))
        report = self.report()
        timeline = report["chronology"]
        self.assertEqual((timeline["coverage"], timeline["failed_jobs"]), ("complete", 2))
        history, other = timeline["histories"]
        self.assertEqual((history["run_id"], history["tested_revision"]), (101, "a" * 40))
        self.assertEqual((history["first_failure_job_id"], history["latest_job_id"],
                          history["latest_outcome"]), (11, 3, "success"))
        rows = history["attempts"]
        self.assertEqual([j["job_id"] for j in rows], [11, 20, 3])
        self.assertEqual([j["outcome"] for j in rows], ["failure", "success", "success"])
        for number, row in enumerate(rows, 1):
            self.assertEqual(row["job_url"], f"{SITE}/actions/runs/101/job/{row['job_id']}")
            self.assertEqual(row["attempt_url"], f"{SITE}/actions/runs/101/attempts/{number}")
        self.assertEqual(rows[0]["first_assertion"], report["single_revision"][0]["signature"])
        self.assertEqual(rows[0]["first_assertion"]["line"], 38)
        self.assertEqual(other["first_failure_job_id"], 12)
        successes = report["candidates"][0]["failed_jobs"][0]["later_successes"]
        self.assertEqual([j["job_id"] for j in successes], [20, 3])
        self.assertEqual(report["flakiness"], "unknown")
        self.jobs.extend(self.jobs)
        self.jobs.reverse()
        self.assertEqual(json.dumps(self.report()), json.dumps(report))

    def test_first_failure_survives_success_then_another_failure(self):
        later = dict(self.jobs[0], job_id=4, run_attempt=3, log_sha256=self.jobs[1]["log_sha256"])
        self.second.rename(self.directory / ("101-3-4-" + "a" * 40 + ".txt"))
        self.data["jobs"] = [later, self.jobs[-1], self.jobs[0]]
        timeline = self.report()["chronology"]
        self.assertEqual(timeline["failed_jobs"], 2)
        history, = timeline["histories"]
        self.assertEqual((history["first_failure_job_id"], history["latest_job_id"],
                          history["latest_outcome"]), (11, 4, "failure"))
        self.assertEqual([j["job_id"] for j in history["attempts"]], [11, 20, 4])

    def test_missing_first_and_middle_attempts_leave_success_unknown(self):
        self.data["jobs"] = [dict(self.jobs[-1], run_attempt=10**12, job_id=5), self.jobs[-1]]
        report = self.report()
        self.assertFalse(report["inventory_complete"])
        self.assertEqual(report["shared_failure"], "unknown")
        gap, = report["gaps"]
        self.assertEqual(gap["reason"], "missing_run_attempt")
        self.assertEqual(gap["missing_attempt_ranges"], [[1, 1], [3, 10**12 - 1]])
        history, = report["chronology"]["histories"]
        self.assertEqual(history["missing_attempt_ranges"], gap["missing_attempt_ranges"])
        self.assertEqual((history["coverage"], history["latest_outcome"]), ("unknown", "success"))
        self.assertIsNone(history["first_failure_job_id"])

    def test_truncated_and_complete_green_inventories_are_distinct(self):
        self.data["jobs"] = [dict(self.jobs[-1], run_attempt=1)]
        timeline = attempts.analyze(self.data, self.directory)["chronology"]
        self.assertEqual((timeline["coverage"], timeline["failed_jobs"]), ("complete", 0))
        self.assertIsNone(timeline["histories"][0]["first_failure_job_id"])
        for flag in (False, 1, None):
            self.data["complete"] = flag
            report = self.report()
            self.assertEqual(report["gaps"][0]["reason"], "incomplete_inventory")
            self.assertEqual(report["chronology"]["coverage"], "unknown")
            self.assertEqual(report["chronology"]["histories"][0]["coverage"], "unknown")
            self.assertEqual(report["shared_failure"], "unknown")
        self.data["jobs"] = []
        self.assertEqual(self.report()["chronology"]["coverage"], "unknown")

    def test_another_job_or_checkout_cannot_supply_coverage(self):
        for changes in (dict(name="Browser"), dict(name="browser [2]"),
                        dict(tested_revision="c" * 40)):
            with self.subTest(changes=changes):
                self.data["jobs"] = [self.jobs[0], dict(self.jobs[-1], **changes)]
                report = self.report()
                self.assertTrue(report["inventory_complete"])
                self.assertEqual(report["shared_failure"], "unknown")
                timeline = report["chronology"]
                self.assertEqual(timeline["coverage"], "unknown")
                histories = {h["latest_job_id"]: h for h in timeline["histories"]}
                self.assertEqual(histories[11]["missing_attempt_ranges"], [[2, 2]])
                self.assertEqual(histories[11]["latest_outcome"], "failure")
                self.assertEqual(histories[20]["missing_attempt_ranges"], [[1, 1]])
                self.assertIsNone(histories[20]["first_failure_job_id"])
                if "name" in changes:
                    self.assertNotEqual(histories[11]["name_digest"], histories[20]["name_digest"])

    def test_green_on_new_head_is_a_separate_run_even_for_same_checkout(self):
        green = dict(self.jobs[-1], run_id=103, run_attempt=1, revision="c" * 40)
        self.data["jobs"] = [green, self.jobs[0]]
        report = self.report()
        failed, passed = report["chronology"]["histories"]
        self.assertEqual((failed["latest_outcome"], passed["latest_outcome"]), ("failure", "success"))
        self.assertEqual(passed["attempts"][0]["head_sha"], "c" * 40)
        self.assertEqual(passed["attempts"][0]["job_url"], f"{SITE}/actions/runs/103/job/20")
        for group in report["single_revision"]:
            self.assertEqual(group["failed_jobs"][0]["later_successes"], [])

    def test_gaps_preserve_original_outcome_without_promoting_a_later_assertion(self):
        self.first.write_bytes(b"1) [incomplete]\n" + self.first.read_bytes())
        self.jobs[0]["log_sha256"] = hashlib.sha256(self.first.read_bytes()).hexdigest()
        self.jobs[-1]["conclusion"] = "SYNTHETIC_UNKNOWN"
        for complete in (True, False):
            self.jobs[0]["log_complete"] = complete
            report = self.report()
            self.assertNotIn("SYNTHETIC_UNKNOWN", json.dumps(report))
            history, other = report["chronology"]["histories"]
            self.assertEqual((history["coverage"], other["coverage"]), ("unknown", "complete"))
            self.assertEqual(history["latest_outcome"], "unknown")
            self.assertEqual(history["first_failure_job_id"], 11)
            self.assertIsNone(history["attempts"][0]["first_assertion"])
            self.assertEqual(history["attempts"][0]["job_url"], f"{SITE}/actions/runs/101/job/11")

    def test_aggregate_only_and_out_of_scope_jobs_supply_no_history(self):
        self.data["jobs"] = [self.jobs[2]]
        for extra in ([], [dict(self.jobs[0], repository="example/other")]):
            self.data["jobs"].extend(extra)
            report = self.report()
            self.assertEqual(report["chronology"], dict(coverage="unknown", histories=[], failed_jobs=0))
            self.assertEqual(report["shared_failure"], "unknown")
            self.assertEqual([g["job_id"] for g in report["aggregate_failures"]], [19])

    def test_missing_unreviewed_or_wrong_scope_registry(self):
        result = self.cli()
        self.assertEqual(json.loads(result.stdout)["ownership_gaps"], ["missing_registry"])
        original = self.owners
        for changes, reason in [
            (dict(reviewed=False), "unreviewed_registry"),
            (dict(revision_basis="head"), "unreviewed_registry"),
            (dict(workflow_id=9), "scope_mismatch"),
            (dict(repository="example/other"), "scope_mismatch"),
            (dict(complete=False), "incomplete_registry"),
        ]:
            with self.subTest(changes=changes):
                self.owners = dict(original, **changes)
                report = self.report()
                self.assertEqual(report["coverage"], "partial")
                self.assertEqual(report["ownership_gaps"], [reason])
                for job in report["candidates"][0]["failed_jobs"]:
                    self.assertIsNone(job["owner"])
                    self.assertNotIn("issue_url", job)
        self.owners = ownership.read(HERE / "owners.json")
        self.assertEqual(self.report()["ownership_gaps"], ["unreviewed_registry"])

    def check_unknown(self, reason):
        report = self.report()
        self.assertEqual((report["coverage"], report["shared_failure"]), ("partial", "unknown"))
        self.assertIn(reason, [g["reason"] for g in report["gaps"]])
        self.assertEqual(report["candidates"], [])
        remaining, = report["single_revision"]
        job, = remaining["failed_jobs"]
        self.assertEqual((job["job_id"], job["owner"]), (12, "example/site#1072"))

    def test_truncated_swapped_missing_invalid_or_symlinked_file(self):
        self.first.write_bytes(self.first.read_bytes()[:-1])
        self.check_unknown("unverified_log_digest")
        self.first.write_bytes(self.second.read_bytes())
        self.check_unknown("unverified_log_digest")
        self.first.write_bytes(b"\xff")
        self.jobs[0]["log_sha256"] = hashlib.sha256(b"\xff").hexdigest()
        self.check_unknown("unavailable_log")
        self.first.unlink()
        self.jobs[0].update(log=self.second.read_text(encoding="utf-8"),
                            log_sha256=self.jobs[1]["log_sha256"], path=str(self.second))
        self.check_unknown("unavailable_log")
        self.first.symlink_to(self.second)
        self.check_unknown("unavailable_log")

    def test_job_metadata_binds_file_and_requires_download_and_checkout(self):
        original = self.jobs[0]
        for changes, reason in [
            (dict(tested_revision=None), "unknown_checkout"),
            (dict(tested_revision="../other"), "unknown_checkout"),
            (dict(tested_revision="c" * 40), "unavailable_log"),
            (dict(run_id=999), "unavailable_log"),
            (dict(run_attempt=3), "unavailable_log"),
            (dict(job_id=900), "unavailable_log"),
            (dict(log_complete=False), "unconfirmed_or_truncated_log"),
            (dict(log_complete=1), "unconfirmed_or_truncated_log"),
            (dict(log_sha256=None), "unverified_log_digest"),
            (dict(run_attempt=True), "incomplete_metadata"),
            (dict(repository="example/other"), "job_scope_mismatch"),
            (dict(workflow_id=9), "job_scope_mismatch"),
            (dict(revision="c" * 40), "conflicting_run_head"),
        ]:
            with self.subTest(changes=changes):
                self.jobs[0] = dict(original, **changes)
                self.check_unknown(reason)
        self.jobs[0] = original.copy()
        del self.jobs[0]["log_complete"]
        self.check_unknown("unconfirmed_or_truncated_log")
        self.jobs[0] = original
        self.jobs.append(dict(original, run_attempt=True))
        self.check_unknown("conflicting_job")
        self.jobs[-1] = dict(original, job_id=30)
        self.check_unknown("ambiguous_attempt")
        self.jobs[-1] = dict(original, job_id=30, run_attempt=3)
        del self.jobs[-1]["name"]
        report = self.report()
        self.assertEqual(report["gaps"][0]["reason"], "incomplete_metadata")
        self.assertEqual([h["coverage"] for h in report["chronology"]["histories"]],
                         ["unknown", "unknown"])

    def test_replacement_between_stat_and_open_is_unavailable_even_with_same_bytes(self):
        replacement = self.directory / "replacement"
        replacement.write_bytes(self.first.read_bytes())
        original_open = attempts.no_follow

        def replace_before_open(path, flags):
            if Path(path) == self.first:
                replacement.replace(self.first)
            return original_open(path, flags)

        with patch.object(attempts, "no_follow", replace_before_open):
            self.check_unknown("unavailable_log")

    def test_distinct_heads_testing_one_checkout_are_not_a_shared_candidate(self):
        self.jobs[1]["tested_revision"] = "a" * 40
        self.second.rename(self.directory / ("102-1-12-" + "a" * 40 + ".txt"))
        report = self.report()
        self.assertEqual(report["shared_failure"], "no_match")
        self.assertEqual(report["candidates"], [])
        self.assertEqual(sorted(len(g["failed_jobs"]) for g in report["single_revision"]), [1, 2])

    def test_no_match_requires_complete_evidence(self):
        self.data["jobs"] = self.jobs[1:2]
        self.assertEqual(self.report()["shared_failure"], "no_match")
        self.assertEqual(attempts.analyze(self.data, self.directory)["shared_failure"], "unknown")
        self.data["complete"] = False
        self.assertEqual(self.report()["shared_failure"], "unknown")
        self.data["complete"] = True
        self.data["jobs"].append(dict(self.jobs[-1], run_attempt=3))
        self.check_unknown("missing_run_attempt")
        self.data["jobs"] = []
        self.assertEqual(self.report()["shared_failure"], "unknown")

    def test_untrusted_text_is_inert_private_and_read_only(self):
        marker = self.home / "marker"
        noise = f"$(touch {marker})\n::warning::SYNTHETIC_MARKER\n".encode()
        self.first.write_bytes(noise + self.first.read_bytes())
        self.jobs[0]["log_sha256"] = hashlib.sha256(self.first.read_bytes()).hexdigest()
        self.workflow.write_text(json.dumps(self.data), encoding="utf-8")

        def snapshot():
            return {p: p.read_bytes() for p in self.home.rglob("*") if p.is_file()}

        before = snapshot()
        result = self.cli(self.registry)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(json.loads(result.stdout)["shared_failure"], "observed")
        for value in ("SYNTHETIC_MARKER", "touch", "Back", "getByRole", "home.spec", "browser",
                      self.first.name, self.jobs[0]["log_sha256"], str(self.home)):
            self.assertNotIn(value, result.stdout)
        self.assertFalse(marker.exists())
        self.assertEqual(snapshot(), before)

    def test_invalid_inventory_fails_without_echo(self):
        for text in ('{"private":1,"private":2}', '{"repository":"private","jobs":[]}', 'private'):
            self.workflow.write_text(text, encoding="utf-8")
            result = self.cli(self.registry)
            self.assertEqual((result.returncode, result.stdout), (2, ""))
            self.assertEqual(result.stderr, "Cannot read or validate attempt inputs.\n")
