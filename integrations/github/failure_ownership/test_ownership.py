"""Synthetic ownership routing through the real cluster parser."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(ROOT))

from integrations.github.failure_ownership import ownership


def shared(report):
    return report["candidates"][0]["failed_jobs"]


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        env = patch.dict(os.environ, HOME=home.name, PYTHONNOUSERSITE="1")
        env.start()
        self.addCleanup(env.stop)
        self.data = ownership.read(HERE / "jobs.json")
        self.registry = ownership.read(HERE / "owners.json")
        self.entry = self.registry["mappings"][0]
        self.jobs = self.data["jobs"]

    def report(self):
        return ownership.analyze(self.data, self.registry)

    def test_seven_back_failures_and_two_distinct_controls(self):
        report = self.report()
        self.assertEqual(report["coverage"], "complete")
        self.assertEqual(len(report["candidates"]), 1)
        self.assertEqual([j["job_id"] for j in shared(report)], list(range(11, 18)))
        for job in shared(report):
            self.assertEqual(job["owner"], "example/site#1072")
            self.assertEqual(job["recommendation"], "attach_evidence")
        controls = report["single_revision"]
        self.assertEqual(sorted((g["signature"]["line"], j["job_id"])
                                for g in controls for j in g["failed_jobs"]),
                         [(24, 18), (38, 11)])
        for group in controls:
            job = group["failed_jobs"][0]
            self.assertEqual(job["recommendation"], "investigate_locally")
            self.assertIsNone(job["owner"])
            self.assertEqual(job["reason"], "no_mapping")

    def test_rerun_aggregate_and_duplicate_delivery(self):
        report = self.report()
        self.assertEqual(shared(report)[0]["later_successes"][0]["job_id"], 20)
        gate, = report["aggregate_failures"]
        self.assertEqual(gate["job_id"], 19)
        self.assertEqual(gate["recommendation"], "investigate_locally")
        self.assertFalse(report["required_checks_waived"])
        self.assertEqual((report["cause"], report["flakiness"]), ("unknown", "unknown"))
        self.jobs.append(self.jobs[0])
        self.jobs.reverse()
        self.assertEqual(self.report(), report)
        self.jobs.append(dict(self.jobs[0], conclusion="success"))
        with self.assertRaises(ValueError):
            self.report()

    def test_closed_owner_retires_mapping_only_for_exact_matches(self):
        self.registry["issue_states"]["1072"] = "closed"
        report = self.report()
        for job in shared(report):
            self.assertEqual(job["recommendation"], "retire_mapping")
            self.assertEqual(job["owner"], "example/site#1072")
        for group in report["single_revision"]:
            self.assertIsNone(group["failed_jobs"][0]["owner"])

    def test_every_signature_component_matters(self):
        original = self.entry["signature"]
        for key, value in original.items():
            with self.subTest(field=key):
                if isinstance(value, list):
                    value = value + ["other"]
                elif isinstance(value, str):
                    value += " changed"
                else:
                    value += 1
                self.entry["signature"] = dict(original, **{key: value})
                self.assertEqual(shared(self.report())[0]["reason"], "no_mapping")

    def test_ranges_are_exact_and_scoped_per_failure(self):
        revision = self.entry["revisions"].pop(2)
        jobs = shared(self.report())
        self.assertEqual(jobs[2]["reason"], "outside_reviewed_range")
        self.assertIsNone(jobs[2]["owner"])
        other = dict(self.entry, issue=9, revisions=[revision])
        self.registry["mappings"].extend([self.entry, other])
        self.registry["issue_states"]["9"] = "open"
        jobs = shared(self.report())
        self.assertEqual(jobs[2]["owner"], "example/site#9")
        self.assertEqual(jobs[1]["owner"], "example/site#1072")
        other["revisions"].append(self.jobs[1]["revision"])
        report = self.report()
        self.assertEqual(report["coverage"], "partial")
        self.assertEqual(report["ownership_gaps"], ["conflicting_owners"])
        self.assertIsNone(shared(report)[1]["owner"])
        self.registry["mappings"].reverse()
        self.assertEqual(self.report(), report)

    def test_existing_cluster_export_with_partial_coverage(self):
        export = ownership.read(HERE.parent / "failure_clusters" / "sample.json")
        export.update(repository="example/site", workflow_id=7)
        report = ownership.analyze(export, self.registry)
        self.assertEqual(report["coverage"], "partial")
        self.assertEqual([j["owner"] for j in shared(report)], ["example/site#1072"] * 3)
        gap, = report["gaps"]
        self.assertEqual((gap["job_id"], gap["reason"]), (15, "unconfirmed_or_truncated_log"))
        self.assertEqual(report["single_revision"][0]["failed_jobs"][0]["reason"], "no_mapping")

    def test_singles_can_match_alongside_missing_or_unsupported_evidence(self):
        self.data["complete"] = False
        self.data["jobs"] = self.jobs[:3]
        self.jobs[0]["log"] += "3) [mobile] incomplete"
        del self.jobs[1]["log"]
        del self.jobs[2]["revision"]
        report = self.report()
        self.assertFalse(report["inventory_complete"])
        self.assertEqual(report["coverage"], "partial")
        self.assertEqual([(g["job_id"], g["reason"]) for g in report["gaps"]],
                         [(11, "unsupported_or_partial_failure"), (12, "missing_log"),
                          (13, "incomplete_metadata")])
        for gap in report["gaps"]:
            self.assertEqual(gap["recommendation"], "investigate_locally")
            self.assertEqual(gap["conclusion"], "failure")
        self.assertEqual(report["candidates"], [])
        self.assertEqual([g["failed_jobs"][0]["owner"] for g in report["single_revision"]],
                         ["example/site#1072", None])

    def test_unknown_is_different_from_a_complete_negative(self):
        for registry, reason in [
            (None, "missing_registry"),
            (dict(self.registry, workflow_id=True), "missing_scope"),
            (dict(self.registry, workflow_id=8), "scope_mismatch"),
            (dict(self.registry, repository="example/other"), "scope_mismatch"),
            (dict(self.registry, reviewed=1), "unreviewed_registry"),
            (dict(self.registry, complete=False), "incomplete_registry"),
            (dict(self.registry, issue_states={}), "unknown_issue_state"),
            (dict(self.registry, issue_states={"1072": "unavailable"}), "unknown_issue_state"),
        ]:
            with self.subTest(reason=reason):
                report = ownership.analyze(self.data, registry)
                self.assertEqual(report["coverage"], "partial")
                self.assertEqual(report["ownership_gaps"], [reason])
                job = shared(report)[0]
                self.assertEqual(job["reason"], reason)
                self.assertIsNone(job["owner"])
                self.assertEqual(job["recommendation"], "investigate_locally")
        self.registry["mappings"] = []
        report = self.report()
        self.assertEqual(report["coverage"], "complete")
        self.assertEqual(shared(report)[0]["reason"], "no_mapping")

    def test_invalid_mapping_is_not_a_negative(self):
        for changes in [dict(issue=True), dict(revisions=[]), dict(revisions=["abc"]),
                        dict(signature={}), dict(signature=dict(self.entry["signature"], line=True))]:
            self.registry["mappings"] = [dict(self.entry, **changes)]
            with self.assertRaises(ValueError):
                self.report()

    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "integrations.github.failure_ownership.ownership",
                               *args], cwd=ROOT, capture_output=True, text=True)

    def test_cli_omitted_registry_preserves_failures_as_unknown(self):
        result = self.cli(HERE / "jobs.json")
        self.assertEqual(result.returncode, 0)
        report = json.loads(result.stdout)
        self.assertEqual(report["coverage"], "partial")
        self.assertEqual(report["ownership_gaps"], ["missing_registry"])
        self.assertEqual([job["reason"] for job in shared(report)], ["missing_registry"] * 7)

    def test_cli_redaction_and_read_only_inputs(self):
        jobs = self.home / "jobs.json"
        owners = self.home / "owners.json"
        jobs.write_text(json.dumps(self.data), encoding="utf-8")
        owners.write_text(json.dumps(self.registry), encoding="utf-8")
        result = self.cli(jobs, owners)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "")
        self.assertEqual(json.loads(result.stdout), self.report())
        for text in ("Homepage", "getByRole", "Back", "browser", "home.spec.ts", "visible"):
            self.assertNotIn(text, result.stdout)
        self.assertEqual(jobs.read_text(encoding="utf-8"), json.dumps(self.data))
        self.assertEqual(owners.read_text(encoding="utf-8"), json.dumps(self.registry))
        self.assertEqual(set(self.home.iterdir()), {jobs, owners})

    def test_cli_missing_file_or_duplicate_keys_do_not_leak_input(self):
        path = self.home / "sensitive"
        for data in (None, '{"sensitive":1, "sensitive":2}'):
            if data:
                path.write_text(data, encoding="utf-8")
            result = self.cli(HERE / "jobs.json", path)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertNotIn("sensitive", result.stderr)


if __name__ == "__main__":
    unittest.main()
