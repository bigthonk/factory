"""Offline sign-test checks. Run python3 -m unittest metrics.decision_gain.test_inference."""
from itertools import product
from math import log10
import unittest

from metrics.decision_gain import evaluate_pairs, format_markdown
from metrics.decision_gain.test_decision_gain import _make_pair


def _pairs(changes, family="routing", *, supported=False):
    return [
        _make_pair(f"{family}-{i}", family, ctrl={"outcome": control},
                   treat={"outcome": treatment}, restraint_supported=supported)
        for i, (control, treatment) in enumerate(changes)
    ]


def _gain(summary):
    return summary["metrics"]["net_directional_gain"]


class DirectionalInferenceTests(unittest.TestCase):
    def test_balanced_reversals_separate_utility_from_signs(self):
        rows = _pairs([("incorrect", "abstain"), ("abstain", "incorrect")] * 10)
        report = evaluate_pairs(rows, aggregate=True)
        self.assertNotIn("pairs", report)
        overall = report["overall"]
        self.assertEqual(overall["arm_outcomes"]["control"], overall["arm_outcomes"]["treatment"])
        self.assertEqual(overall["transitions"]["incorrect->abstain"], 10)
        self.assertEqual(overall["transitions"]["abstain->incorrect"], 10)
        self.assertEqual(overall["categories"]["unsupported_abstention"]["count"], 10)
        self.assertEqual(overall["categories"]["regression"]["count"], 10)
        self.assertEqual(overall["metrics"]["net_correct_gain"]["discordant_pairs"], 0)
        gain = _gain(overall)
        self.assertEqual(gain["estimate"], -0.5)
        self.assertEqual(gain["improved_count"], 0)
        self.assertEqual(gain["utility_discordant_pairs"], 10)
        self.assertEqual(gain["discordant_pairs"], 20)
        self.assertEqual(gain["sign_test_basis"], {
            "ordering": ["incorrect", "abstain", "correct"],
            "up": 10, "down": 10, "ties": 0, "estimate": 0.0,
        })
        self.assertEqual(gain["sign_test_exact_p"], 1.0)
        self.assertEqual(gain["sign_test_exact_p_log10"], 0.0)
        self.assertIn("exact_p_ge_0.05", gain["uncertainty_flags"])
        markdown = format_markdown(report)
        self.assertIn("descriptive utility): -50.0%", markdown)
        self.assertIn("ordinal exact p >= 0.05", markdown)
        self.assertEqual(markdown.count("ordinal change 0.0% (10 up, 10 down, 0 tied)"), 2)

    def test_swapping_outcomes_inverts_signs_and_keeps_ties_out_of_test(self):
        changes = [("incorrect", "abstain")] * 4 + [
            ("incorrect", "correct"), ("abstain", "correct"),
            ("abstain", "incorrect"), ("correct", "correct"),
        ]
        # Keep authorization and briefing metadata on their original arms.
        for outcomes, up, down in ((changes, 6, 1), ([(t, c) for c, t in changes], 1, 6)):
            gain = _gain(evaluate_pairs(_pairs(outcomes))["overall"])
            basis = gain["sign_test_basis"]
            self.assertEqual((basis["up"], basis["down"], basis["ties"]), (up, down, 1))
            self.assertEqual(basis["estimate"], (up - down) / 8)
            self.assertEqual(gain["discordant_pairs"], 7)
            self.assertEqual(gain["sign_test_exact_p"], 0.125)

    def test_family_rollups_include_restraint_and_one_sided_changes(self):
        rows = _pairs([("incorrect", "abstain")] * 6, "restraint", supported=True)
        rows += _pairs([("correct", "incorrect")] * 8, "loss")
        rows += _pairs([("incorrect", "abstain")] * 2, "unsupported")
        report = evaluate_pairs(rows)
        families = report["by_task_family"]
        self.assertEqual(families["restraint"]["categories"]["supported_restraint"]["count"], 6)
        for family, estimate, n in (("restraint", 1, 6), ("loss", -1, 8), ("unsupported", 0, 2)):
            gain = _gain(families[family])
            self.assertEqual(gain["estimate"], estimate)
            self.assertEqual(gain["discordant_pairs"], n)
            self.assertEqual(gain["sign_test_exact_p"], 2 / 2**n)
        unsupported = _gain(families["unsupported"])
        self.assertEqual(unsupported["utility_discordant_pairs"], 0)
        self.assertEqual(unsupported["sign_test_basis"]["estimate"], 1.0)
        self.assertNotIn("sign_test_basis", _gain(families["restraint"]))
        family_row = next(line for line in format_markdown(report).splitlines()
                          if line.startswith("| unsupported |"))
        self.assertIn("utility 0.0%", family_row)
        self.assertIn("ordinal change +100.0% (2 up, 0 down, 0 tied), exact sign p=0.5000", family_row)
        overall = _gain(report["overall"])
        self.assertEqual(overall["estimate"], -2 / 16)
        self.assertEqual(overall["discordant_pairs"], 16)
        self.assertEqual(overall["sign_test_exact_p"], 1.0)

    def test_ties_are_distinct_from_missing_and_excluded_pairs(self):
        rows = _pairs([(x, x) for x in ("incorrect", "abstain", "correct")])
        rows += _pairs([("incorrect", "abstain")], "missing", supported=None)
        rows += _pairs([("abstain", "incorrect")], "excluded")
        rows[-1]["treatment"]["briefing_access_authorized"] = False
        report = evaluate_pairs(rows)
        overall = report["overall"]
        self.assertEqual(overall["pair_counts"], dict(total=5, scored=3, incomplete=1, contaminated=1))
        self.assertEqual(overall["missing_reasons"], {"missing_restraint_assessment": 1})
        self.assertEqual(overall["exclusion_reasons"], {"access_boundary_violation": 1})
        gain = _gain(overall)
        self.assertEqual(gain["status"], "zero")
        self.assertEqual(gain["discordant_pairs"], 0)
        self.assertEqual(gain["sign_test_exact_p"], 1.0)
        for family in ("missing", "excluded"):
            gain = _gain(report["by_task_family"][family])
            self.assertEqual(gain["status"], "missing_data")
            self.assertIsNone(gain["estimate"])
            self.assertIsNone(gain["sign_test_exact_p"])

    def test_small_samples_match_enumerated_two_sided_tails(self):
        for n in range(1, 9):
            null = [abs(sum(signs)) for signs in product((-1, 1), repeat=n)]
            for up in range(n + 1):
                with self.subTest(n=n, up=up):
                    changes = [("incorrect", "abstain")] * up + [("abstain", "incorrect")] * (n - up)
                    gain = _gain(evaluate_pairs(_pairs(changes))["overall"])
                    observed = abs(2 * up - n)
                    expected = sum(delta >= observed for delta in null) / len(null)
                    self.assertEqual(gain["discordant_pairs"], n)
                    self.assertEqual(gain["sign_test_exact_p"], expected)
                    self.assertAlmostEqual(gain["sign_test_exact_p_log10"], log10(expected))
                    self.assertFalse(gain["sign_test_exact_p_underflow"])
