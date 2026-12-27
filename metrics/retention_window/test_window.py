"""Offline replay using the real outcomes checker and synthetic observations."""
import copy
import json
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from integrations.exograph.outcomes.retention import assess
from metrics.retention_window import replay
from metrics.retention_window.demo import SCOPE, fixture, sample


def states(window):
    return [row["state"] for row in window["history"]]


class WindowTests(unittest.TestCase):
    def setUp(self):
        self.data = fixture()

    def window(self):
        return replay(self.data, **SCOPE)[0]["window"]

    def test_original_is_preserved_and_history_survives_redelivery(self):
        frozen = copy.deepcopy(self.data)
        original = self.data["originals"][0]["outcome"]
        results, _ = assess(original, "p0")
        reports = replay(self.data, **SCOPE)
        self.assertEqual(self.data, frozen)
        self.assertEqual(reports[0]["original"], results[0])
        window = reports[0]["window"]
        self.assertEqual(states(window), ["retained", "unknown", "reversal", "unknown",
                                          "replacement", "restoration"])
        self.assertEqual(window["gaps"], [3, 5])
        self.assertEqual(window["history"][1]["reason"], "missing")
        self.assertEqual(window["history"][3]["reason"], "unverified")
        self.assertEqual(window["first"], dict(reversal=4, replacement=6, restoration=7))
        self.assertEqual((window["verified"], window["planned"]), (4, 6))
        self.data["samples"] *= 2
        self.data["replacements"].append(dict(self.data["replacements"][0], authorized=False,
                                              revision="merge-14", value="absent"))
        self.data["replacements"] *= 2
        rng = random.Random(229)
        for _ in range(10):
            rng.shuffle(self.data["samples"])
            rng.shuffle(self.data["replacements"])
            self.assertEqual(replay(self.data, **SCOPE), reports)

    def test_inconclusive_redelivery_cannot_erase_a_verified_sample_or_mask_a_conflict(self):
        unknown = sample(12, None)
        verified = sample(12, "large")
        for pair in ([unknown, verified], [verified, unknown]):
            self.data["samples"] = pair
            self.assertEqual(states(self.window())[0], "retained")
            self.assertEqual(self.window()["verified"], 1)
        self.data["samples"] = [verified, unknown, sample(12, "absent")]
        with self.assertRaises(ValueError):
            self.window()

    def test_only_matching_claims_need_a_planned_revision(self):
        expected = self.window()
        row = sample(99, "absent")
        trial = row["outcome"]["trials"][0]
        trial["actions"][0]["id"] = trial["check"]["artifact"] = "other-pool"
        self.data["samples"].append(row)
        self.assertEqual(self.window(), expected)
        self.data["samples"].append(sample(99, "absent"))
        with self.assertRaises(ValueError):
            self.window()

    def test_first_change_and_restoration_survive_gaps_and_recurrence(self):
        values = ["absent", None, "large", "absent", "large", "large"]
        self.data["samples"] = [sample(n, value) for n, value in enumerate(values, 12)]
        window = self.window()
        self.assertEqual(window["first"], dict(reversal=2, replacement=None, restoration=4))
        self.assertEqual(states(window), ["reversal", "unknown", "restoration",
                                          "reversal", "restoration", "retained"])

    def test_authorized_value_is_distinct_from_an_unexplained_regression(self):
        self.data["samples"] = [sample(16, "medium"), sample(17, "medium")]
        window = self.window()
        self.assertEqual(window["first"], dict(replacement=6, reversal=None, restoration=None))
        self.assertEqual(states(window)[-2:], ["replacement", "replacement"])
        proof = self.data["replacements"][0]
        self.data["replacements"].append(dict(proof, revision="merge-17", authorized=False))
        self.assertEqual(states(self.window())[-2:], ["replacement", "reversal"])
        for change in (dict(authorized=False), dict(value="different"), dict(revision="merge-15")):
            self.data["replacements"] = [dict(proof, **change)]
            self.assertEqual(self.window()["first"], dict(reversal=6, replacement=None,
                                                          restoration=None))
        self.data.pop("replacements")
        self.assertEqual(self.window()["first"]["reversal"], 6)

    def test_verified_restoration_ends_a_replacement(self):
        self.data["revisions"].append("merge-18")
        self.data["samples"] = [sample(16, "medium"), sample(17, "large"), sample(18, "medium")]
        self.assertEqual(self.window()["first"], dict(replacement=6, restoration=7, reversal=8))

    def test_unverified_values_never_establish_change_or_restoration(self):
        row = sample(16, "medium")
        self.data["samples"] = [sample(12, "absent"), row]
        trial = row["outcome"]["trials"][0]
        check = trial["check"]
        for change in (dict(independent=False), dict(by="READER"), dict(observed=None),
                       dict(artifact="other"), dict(revision="head"), dict(evidence="other"),
                       dict(minute=6), dict(attempt="b"), dict(by="Author", observed="large")):
            with self.subTest(change=change):
                trial["check"] = dict(check, **change)
                self.assertEqual(states(self.window())[4], "unknown")
        trial["check"] = check
        for key in ("acceptance", "landing"):
            saved = row["outcome"].pop(key)
            self.assertEqual(states(self.window())[4], "unknown")
            row["outcome"][key] = saved
        row["outcome"]["events"].append(dict(kind="reopened", issue="16", id="o", minute=9))
        self.assertEqual(states(self.window())[4], "unknown")

    def test_missing_is_distinct_from_full_retention_and_explicit_absence(self):
        self.data["samples"] = []
        self.assertEqual(self.window()["gaps"], [2, 3, 4, 5, 6, 7])
        self.assertEqual(self.window()["verified"], 0)
        self.data["samples"] = [sample(n, "large") for n in range(12, 18)]
        self.assertEqual(states(self.window()), ["retained"] * 6)
        self.assertEqual(self.window()["gaps"], [])
        self.data["samples"][-1] = sample(17, "absent")
        self.assertEqual(self.window()["first"]["reversal"], 7)

    def test_later_success_cannot_create_original_retention(self):
        check = self.data["originals"][0]["outcome"]["trials"][0]["check"]
        for value, retained in ((None, None), ("absent", False)):
            check["observed"] = value
            result = replay(self.data, **SCOPE)[0]
            self.assertIs(result["original"]["retained"], retained)
            self.assertIsNone(result["window"])

    def test_interleaved_claims_have_separate_windows_and_start_slots(self):
        def other(number, value):
            row = sample(number, value)
            trial = row["outcome"]["trials"][0]
            trial["actions"][0]["id"] = trial["check"]["artifact"] = "other"
            return row

        self.data["originals"].append(other(14, "large"))
        self.data["samples"].extend([other(13, "absent"), other(15, "large"), other(16, "medium")])
        reports = replay(self.data, **SCOPE)
        self.assertEqual(reports[0]["window"]["gaps"], [3, 5])
        self.assertEqual(reports[1]["slot"], 4)
        self.assertEqual(states(reports[1]["window"]), ["retained", "reversal", "unknown"])

    def test_claim_matching_is_exact(self):
        for key in ("writer", "evidence", "expected"):
            row = sample(12, "absent")
            trial = row["outcome"]["trials"][0]
            if key == "evidence":
                trial[key] = trial["actions"][0][key] = trial["check"][key] = "limit-R2"
            elif key == "expected":
                trial["actions"][0][key] = "Large"
            else:
                trial[key] = "Author"
            self.data["samples"] = [row]
            self.assertEqual(self.window()["verified"], 0)

    def test_reject_foreign_scope_conflicts_and_malformed_proof(self):
        for name in SCOPE:
            for section in ("originals", "samples", "replacements"):
                data = fixture()
                row = data[section][0]
                row.get("outcome", row)[name] = "foreign"
                with self.subTest(name=name, section=section), self.assertRaises(ValueError):
                    replay(data, **SCOPE)
        proof = self.data["replacements"][0]
        for change in (dict(original="merge-12"), dict(authorized=1), dict(correction="limit-r2"),
                       dict(artifact="other"), dict(revision="merge-11")):
            with self.assertRaises(ValueError):
                replay(dict(self.data, replacements=[dict(proof, **change)]), **SCOPE)
        for change in (dict(revisions=["merge-11"] * 2), dict(originals=self.data["originals"] * 2),
                       dict(samples=[sample(12, "absent"), sample(12, "large")]),
                       dict(replacements=[proof, dict(proof, authorized=False)]),
                       dict(samples=[dict(sample(15, "large"), trial=True)])):
            with self.assertRaises(ValueError):
                replay(dict(self.data, **change), **SCOPE)

    def test_cli_redacts_inputs_and_errors_in_isolated_home(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "private-input"

            def run(text):
                path.write_text(text, encoding="utf-8")
                return subprocess.run(
                    [sys.executable, "-m", "metrics.retention_window", "--input", str(path),
                     "--project", "p0", "--repository", "sample/pools", "--vault", "demo"],
                    env={"HOME": home, "PYTHONNOUSERSITE": "1"}, timeout=10,
                    capture_output=True, text=True)

            result = run(json.dumps(self.data))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), replay(self.data, **SCOPE))
            for private in ("merge-", "limit-r", "pool-choice", "reader", "medium", "sample/pools"):
                self.assertNotIn(private, result.stdout + result.stderr)
            for text in ('{"secret":1,"secret":2}', '{"secret":NaN}',
                         json.dumps(dict(self.data, extra="secret"))):
                result = run(text)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr, "Invalid arguments or retention evidence. See --help.\n")
