import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from metrics.model_comparison import compare


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.issues = compare.read_issues(compare.FIXTURE)
        self.output = compare.report(self.issues)

    def test_assignment_mix_reverses_observed_rates_and_cost(self):
        # Verification, first pass and cents per verified issue, in that order.
        expected = {
            "fix / Python / small / low": {
                "finch-2": ("2/2", "2/2", "50.00"),
                "lark-1": ("6/7", "5/6", "62.50"),
            },
            "fix / Python / large / high": {
                "finch-2": ("4/7", "1/4", "210.00"),
                "lark-1": ("1/2", "0/1", "240.00"),
            },
            "Pooled across task classes and difficulty": {
                "finch-2": ("6/9", "3/6", "156.67"),
                "lark-1": ("7/9", "5/7", "87.86"),
            },
        }
        observed = {}
        for line in self.output.splitlines():
            if line.startswith("## "):
                cohort = line[3:]
            if line.startswith("| generation |"):
                cells = line[2:-2].split(" | ")
                observed.setdefault(cohort, {})[cells[2]] = (
                    cells[5].split()[0], cells[6].split()[0], cells[-1]
                )
        self.assertEqual(observed, expected)

    def test_every_dimension_splits_rows(self):
        for key in ("task_type", "language", "size", "risk", "role", "provider", "model_version"):
            with self.subTest(key=key):
                issues = compare.read_issues(compare.FIXTURE)
                one, two = issues["work-2"], issues["work-3"]
                if key in compare.COHORT:
                    two[key] = "other"
                else:
                    two["attempts"][0][key] = "review" if key == "role" else "other"
                groups = compare.group_attempts({"one": one, "two": two})
                self.assertEqual(sum(len(groups[c]) for c in groups if c), 2)
                self.assertEqual(len(groups[()]), 1 if key in compare.COHORT else 2)

    def test_retries_add_cost_and_work_but_no_extra_issue(self):
        self.assertIn("generation | grove | lark-1 | 7 | 8 | 6/7", self.output)
        self.assertIn("325 (0 missing) | 14 (0 missing) | 375 (0 missing) | 62.50", self.output)
        self.assertIn("review | grove | lark-1 | 2 | 2 | 2/2", self.output)
        self.assertIn("rescue | bay | finch-2 | 2 | 2 | 1/2", self.output)

    def test_missing_values_and_real_zeroes(self):
        self.assertIn("90 (1 missing) | n/a |", self.output)
        self.assertIn("0 (1 missing) | 2 (1 missing)", self.output)
        self.assertIn("0/0 n/a (1 missing)", self.output)
        self.assertIn("n/a (1 missing) | n/a (1 missing) | 20 (0 missing) | n/a", self.output)
        rows = [self.issues["work-2"], self.issues["work-3"]]
        rows[1]["first_check_passed"] = None
        attempts = [r["attempts"][0] for r in rows]
        for attempt in attempts:
            attempt["billed_cents"] = 0
        cells = compare.summarize(rows, attempts)
        self.assertEqual(cells[3], "1/1 100.0% [20.7%, 100.0%] (1 missing)")
        self.assertEqual(cells[-1], "0.00")
        rows[1]["verified"] = None
        self.assertEqual(compare.summarize(rows, attempts)[-1], "n/a")

    def test_no_verified_results(self):
        issue = self.issues["work-7"]
        cells = compare.summarize([issue], issue["attempts"])
        self.assertEqual(cells[2], "0/1 0.0% [0.0%, 79.3%] (0 missing)")
        self.assertEqual(cells[3], "0/0 n/a (0 missing)")
        self.assertEqual(cells[-1], "n/a")

    def test_descriptive_and_order_independent(self):
        reverse = dict(reversed(list(self.issues.items())))
        self.assertEqual(compare.report(reverse), self.output)
        self.assertIn("No ranking or routing", self.output)
        self.assertIn("7/9 77.8% [45.3%, 93.7%]", self.output)
        self.assertNotIn("winner", self.output.lower())


class InputTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "snapshot.jsonl"
        self.row = compare.read_issues(compare.FIXTURE)["work-2"]

    def reject(self, content):
        self.path.write_text(content, encoding="utf-8")
        with self.assertRaises(ValueError):
            compare.read_issues(self.path)

    def test_duplicates(self):
        line = json.dumps(self.row)
        self.reject(line.replace("{", '{"issue":"copy",', 1))
        self.reject(line + "\n" + line.replace("work-2", "copy"))
        self.reject(line + "\n" + line.replace("g2", "copy"))

    def test_bad_labels_measures_and_shapes(self):
        for patch in ({"role": "other"}, {"provider": ""}, {"model_version": None},
                      {"rework_tokens": True}, {"human_minutes": -1}, {"billed_cents": 1.2},
                      {"estimated_cents": 42}, {"billed_cents": 2**53}):
            with self.subTest(patch=patch):
                attempt = {**self.row["attempts"][0], **patch}
                self.reject(json.dumps({**self.row, "attempts": [attempt]}))
        for patch in ({"risk": None}, {"verified": 1}, {"first_check_passed": "yes"},
                      {"attempts": []}, {"attempts": [None]}):
            with self.subTest(patch=patch):
                self.reject(json.dumps({**self.row, **patch}))
        self.reject("")
        self.reject("[" * 100000)
        self.row["attempts"][0]["billed_cents"] = 2**53 - 1
        self.path.write_text(json.dumps(self.row), encoding="utf-8")
        self.assertEqual(compare.read_issues(self.path)["work-2"], self.row)

    def test_cli_rejects_bad_line_without_partial_report(self):
        self.path.write_text(json.dumps(self.row) + "\n{}", encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-m", "metrics.model_comparison.compare", str(self.path)],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("line 2", result.stderr)
        self.assertEqual(result.stdout, "")
