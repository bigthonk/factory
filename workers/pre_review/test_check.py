"""Offline selection, execution and handoff tests."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from . import check
else:
    import check


EMPTY = {"access": "public-synthetic", "paths": [], "criteria": []}
JOURNAL = dict(EMPTY, paths=["sample/journal.py"])


class SelectionTests(unittest.TestCase):
    def test_path_classes_and_overlaps(self):
        for path, expected in [
            ("workers/checkpoints/tree.py", {"interrupted_write", "missing_record",
                                             "temporary_ownership"}),
            ("review/route.py", {"missing_record", "uncertain_result"}),
            ("review/adjudication_packet/packet.py", {"interrupted_write",
                                                     "temporary_ownership"}),
            ("sample/export/report.py", set(check.CHECKS)),
            ("workers/pre_review/check.py", set(check.CHECKS)),
        ]:
            with self.subTest(path=path):
                plan, unknown = check.select([path], [])
                self.assertEqual(set(plan), expected | {"happy_path"})
                self.assertEqual(unknown, [])

    def test_explicit_criteria_alone(self):
        for criterion, check_name in [
            ("preserve_prior_write", "interrupted_write"),
            ("require_existing_record", "missing_record"),
            ("distinguish_unknown", "uncertain_result"),
            ("clean_only_owned", "temporary_ownership"),
        ]:
            with self.subTest(criterion=criterion):
                plan, unknown = check.select([], [criterion])
                self.assertEqual(list(plan), ["happy_path", check_name])
                self.assertEqual(unknown, [])

    def test_mixed_coverage_remains_incomplete(self):
        report = check.evaluate(dict(EMPTY, paths=["route.py", "reroute.py"],
                                     criteria=["distinguish_unknown", "other"]))
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(report["unmapped"], ["path[1]", "criterion[1]"])
        self.assertEqual(len(report["checks"]), 3)
        self.assertEqual(report["checks"][-1]["reasons"],
                         ["path[0]/results", "criterion[0]/distinguish_unknown"])

    def test_unavailable_inputs_never_launch(self):
        for request, status in [
            (EMPTY, "missing_data"),
            (dict(EMPTY, paths=["sample/theme.css"]), "unknown_class"),
            (dict(JOURNAL, access="restricted"), "access_refused"),
            ({"paths": ["journal.py"]}, "access_refused"),
            (dict(JOURNAL, command="other"), "invalid_request"),
            (dict(JOURNAL, criteria=[[]]), "invalid_request"),
            (dict(JOURNAL, paths="../journal.py"), "invalid_request"),
            (dict(JOURNAL, paths=["../journal.py"]), "invalid_request"),
            (dict(JOURNAL, paths=["/journal.py"]), "invalid_request"),
            (dict(JOURNAL, paths=["sample/journal.py\n"]), "invalid_request"),
            (dict(JOURNAL, paths=["journal/ "]), "invalid_request"),
            (dict(JOURNAL, paths=["journal/ padded.py"]), "invalid_request"),
        ]:
            with self.subTest(request=request), patch.object(check, "run_check") as run:
                report = check.evaluate(request)
                self.assertEqual(report["status"], status)
                self.assertTrue(report["independent_review_required"])
                self.assertEqual(report["checks"], [])
                run.assert_not_called()


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.homes = self.root / "homes"
        self.homes.mkdir()
        isolate = patch.object(tempfile, "tempdir", str(self.homes))
        isolate.start()
        self.addCleanup(isolate.stop)

    def tearDown(self):
        self.assertEqual(list(self.homes.iterdir()), [])

    def invoke(self, data, *args):
        result = subprocess.run(
            [sys.executable, "-I", str(check.HERE / "check.py"), *args],
            input=data, capture_output=True, cwd=self.root, timeout=25,
            env={"HOME": str(self.root), "TMPDIR": str(self.homes)},
        )
        self.assertEqual(result.stderr, b"")
        return result.returncode, json.loads(result.stdout)

    def test_demo(self):
        code, demo = self.invoke(b"", "--demo")
        self.assertEqual(code, 0)
        self.assertTrue(demo["verified"])
        reports = demo["reports"]
        self.assertEqual(reports["unknown"]["checks"], [])
        self.assertEqual(reports["unknown"]["status"], "unknown_class")
        for report in reports.values():
            self.assertTrue(report["independent_review_required"])
            self.assertTrue(all(row["started"] for row in report["checks"]))
        before = reports["before"]["checks"]
        self.assertEqual([row["check"] for row in before if row["status"] == "failed"],
                         ["interrupted_write", "temporary_ownership"])
        self.assertEqual(before[0]["status"], "passed")
        self.assertEqual([row["status"] for row in reports["after"]["checks"]],
                         ["passed"] * 5)

    def test_exit_codes(self):
        for args, request, status, code in [
            ([], JOURNAL, "passed", 0),
            (["--broken"], JOURNAL, "failed", 1),
            ([], EMPTY, "missing_data", 2),
        ]:
            with self.subTest(args=args, request=request):
                actual, report = self.invoke(json.dumps(request).encode(), *args)
                self.assertEqual((actual, report["status"]), (code, status))
                self.assertTrue(report["independent_review_required"])

    def test_bad_input_refused_without_echo(self):
        for data in [b"invalid", b"\xff", b" " * 65537, b'{"access":"restricted",'
                     b'"access":"public-synthetic","paths":["journal.py"],"criteria":[]}']:
            code, report = self.invoke(data)
            self.assertEqual((code, report["status"]), (2, "invalid_request"))
            self.assertEqual(report["checks"], [])
            self.assertNotIn("restricted", json.dumps(report))

    def test_untrusted_strings_cannot_supply_a_command(self):
        marker = self.root / "marker"
        text = f"$(touch {marker})"
        request = dict(EMPTY, paths=["report.py"], criteria=[text])
        code, report = self.invoke(json.dumps(request).encode())
        self.assertEqual((code, report["status"]), (2, "incomplete"))
        self.assertNotIn("marker", json.dumps(report))
        self.assertFalse(marker.exists())

    def test_only_fixed_arguments_and_disposable_home_reach_child(self):
        (self.root / "journal.py").write_text(
            "import os, pathlib, sys\n"
            "assert sys.argv == ['journal.py', 'save', 'repaired']\n"
            "assert 'SAMPLE_CONTEXT' not in os.environ\n"
            "assert pathlib.Path.home().samefile(pathlib.Path.cwd())\n"
            "assert pathlib.Path(os.environ['TMPDIR']).samefile(pathlib.Path.cwd())\n"
            "assert not sys.stdin.read()\n"
            "pathlib.Path('owned').touch(exist_ok=False)\n"
            "sys.exit(10)\n"
        )
        alias = self.root / "alias"
        alias.symlink_to(self.homes, target_is_directory=True)
        with patch.dict(os.environ, SAMPLE_CONTEXT="private"), patch.object(
            check, "HERE", self.root
        ), patch.object(tempfile, "tempdir", str(alias)):
            for _ in range(2):
                self.assertEqual(check.run_check("happy_path", False), (True, "passed"))

    def test_timeout_kills_probe_and_cleans_up(self):
        (self.root / "journal.py").write_text("import time\ntime.sleep(30)\n")
        with patch.object(check, "HERE", self.root), patch.object(check, "SECONDS", 0.1):
            self.assertEqual(check.run_check("happy_path", False), (True, "timeout"))

    def test_no_response_and_missing_program_are_not_negative_results(self):
        with patch.object(check, "HERE", self.root):
            report = check.evaluate(JOURNAL)
            self.assertEqual(report["status"], "incomplete")
            for row in report["checks"]:
                self.assertEqual((row["started"], row["status"]), (False, "unavailable"))
            for source in ("", "raise RuntimeError"):
                (self.root / "journal.py").write_text(source)
                self.assertEqual(check.run_check("happy_path", False), (True, "no_result"))


if __name__ == "__main__":
    unittest.main()
