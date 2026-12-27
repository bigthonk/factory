"""Synthetic launch through acceptance, using isolated receiver and CLI homes."""
import copy
import json
import subprocess
import sys
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path

from integrations.exograph import delivery_receipts
from integrations.exograph.outcomes import GitHub
from integrations.exograph.outcomes.retention import assess, project_landing
from integrations.exograph.outcomes.test_outcomes import sample
from metrics.handoff_audit import audit
from workers.assignment_evidence import demo, receiver


SAMPLE = Path(__file__).with_name("sample.json")


def launch(attempt):
    request = replace(demo.assignment(attempt, 9, "abstain"), issue="1")
    prepared, selected = delivery_receipts.create_spec(
        request, replace(demo.QUERY, issue="1"), vault="demo", document=demo.DOCUMENT,
        catalog=demo.CATALOG, review=demo.REVIEW, cached_at=95, now=100)
    wire = json.dumps(asdict(prepared.request), default=sorted).encode("ascii")
    with tempfile.TemporaryDirectory() as home:
        response = json.loads(subprocess.check_output(
            [sys.executable, "-I", "-S", receiver.__file__], input=wire, cwd=home,
            env={"HOME": home}, timeout=5))
    entry = delivery_receipts.worker_entry(
        demo.QUERY.repository, "demo", "1", attempt, received_digest=response["receipt"],
        origin=selected, now=105)
    return dict(assignment=selected.assignment, snapshot=selected.evidence,
                selected=asdict(selected), entry=asdict(entry))


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(SAMPLE.read_text(encoding="utf-8"))
        self.trial = self.data["trials"][0]

    def result(self):
        results, bundle = assess(self.data, "p0")
        self.summary = audit.build(bundle["p0"], 0, 10, 10)["summary"]
        return results[0]

    def test_squash_uses_default_branch_revision_and_receiver_receipt(self):
        for key, value in launch("a").items():
            self.assertEqual(self.trial[key], value)
        github = GitHub("sample/pools", "sync", sample())
        args = dict(repository="sample/pools", issue="1", pull=11, attempt="a", event="l")
        self.assertEqual(project_landing(github, **args), self.data["landing"])
        self.assertEqual(self.result(), dict(trial=1, delivered=True, cited=True,
                                             applied=True, retained=True, reverted=False))
        self.trial["check"]["revision"] = github.snapshot["pulls"]["items"]["11"]["head"]
        self.assertIsNone(self.result()["retained"])
        self.assertEqual(self.summary["stages"]["verified"]["missing"], 1)
        self.assertIsNone(project_landing(None, **args))
        for issue, pull in (("3", 13), ("4", 14), ("5", 15), ("6", 16), ("9", 21)):
            self.assertIsNone(project_landing(github, **dict(args, issue=issue, pull=pull)))
        for fields in (dict(issue="01"), dict(pull=True), dict(attempt=""), dict(event=[])):
            with self.assertRaises(ValueError):
                project_landing(github, **dict(args, **fields))

    def test_cited_edit_removed_before_landing(self):
        self.trial["check"]["observed"] = "absent"
        self.assertEqual(self.result(), dict(trial=1, delivered=True, cited=True,
                                             applied=True, retained=False, reverted=True))
        self.assertEqual(self.summary["stages"]["verified"],
                         dict(positive=0, observed=1, missing=0))
        del self.trial["check"]["observed"]
        self.assertIsNone(self.result()["reverted"])
        self.assertEqual(self.summary["stages"]["verified"]["missing"], 1)

    def test_retry_on_same_pull_only_accepted_attempt_gets_credit(self):
        other = copy.deepcopy(self.trial)
        other.update(launch("b"), attempt="b")
        other["check"]["attempt"] = "b"
        self.data["trials"].append(other)
        self.data["events"] += [dict(e, id=e["id"] + "2", attempt="b")
                                for e in self.data["events"][:2]]
        self.data["memory"].append(dict(self.data["memory"][0], attempt="b", id="m2",
                                        worker="next"))
        self.data["landing"]["attempt"] = self.data["acceptance"]["attempt"] = "b"
        results, bundle = assess(self.data, "p0")
        self.assertEqual([r["delivered"] for r in results], [True, True])
        self.assertEqual([r["cited"] for r in results], [True, None])
        self.assertEqual([r["retained"] for r in results], [None, True])
        report = audit.build(bundle["p0"], 0, 10, 10)["summary"]
        self.assertEqual(report["issues"], 1)
        self.assertEqual(report["stages"]["verified"], dict(positive=1, observed=1, missing=1))

    def test_reopen_withholds_check_even_after_another_acceptance(self):
        self.data["events"].append(dict(id="reopen", kind="reopened", issue="1", minute=8))
        self.data["events"].append(dict(self.data["events"][3], id="again", minute=9))
        result = self.result()
        self.assertTrue(result["applied"])
        self.assertIsNone(result["retained"])
        self.assertIsNone(result["reverted"])
        self.assertEqual(self.summary["reopened"], 1)
        self.assertEqual(self.summary["stages"]["verified"]["missing"], 1)

    def test_read_without_action_and_missing_observations(self):
        self.data["memory"][-1]["evidence"] = []
        self.trial.pop("check")
        self.trial["actions"] = []
        self.assertEqual(self.result(), dict(trial=1, delivered=True, cited=False,
                                             applied=False, retained=None, reverted=None))
        self.assertEqual(self.summary["handoff_failures"]["unused"]["positive"], 1)
        self.data["memory"].pop()
        del self.trial["actions"], self.trial["entry"]
        self.assertEqual(self.result(), dict(trial=1, delivered=None, cited=None,
                                             applied=None, retained=None, reverted=None))

    def test_merge_and_citation_cannot_establish_action(self):
        del self.trial["actions"]
        result = self.result()
        self.assertTrue(result["cited"])
        self.assertIsNone(result["applied"])
        self.assertIsNone(result["retained"])
        self.assertEqual(self.summary["stages"]["used"]["missing"], 1)

    def test_missing_or_unrelated_acceptance_and_landing(self):
        for key in ("acceptance", "landing"):
            original = self.data.pop(key)
            self.assertIsNone(self.result()["retained"])
            for field in ("attempt", "revision", "event"):
                self.data[key] = dict(original, **{field: "other"})
                self.assertIsNone(self.result()["retained"])
            self.data[key] = original
        self.data["events"].pop()
        self.assertIsNone(self.result()["retained"])
        self.assertEqual(self.summary["issues"], 0)

    def test_independence_and_exact_check_target(self):
        for row in (self.data["acceptance"], self.trial["check"]):
            original = row.copy()
            for change in (dict(by="READER"), dict(by="Author"), dict(independent=False)):
                row.update(change)
                self.assertIsNone(self.result()["retained"])
                row.update(original)
        for change in (dict(artifact="other"), dict(evidence="different"), dict(attempt="b"),
                       dict(minute=6), dict(revision="head-11")):
            self.trial["check"] = dict(original, **change)
            self.assertIsNone(self.result()["retained"])
            self.assertEqual(self.summary["stages"]["verified"]["missing"], 1)

    def test_delivery_needs_matching_inventory_scope_and_origin(self):
        for key in ("vault", "repository"):
            original = self.data[key]
            self.data[key] = "other"
            self.assertIsNone(self.result()["delivered"])
            self.data[key] = original
        self.trial["selected"]["evidence"] = self.trial["entry"]["origin"]["evidence"] = "0" * 64
        self.assertIsNone(self.result()["delivered"])
        self.trial["snapshot"] = "0" * 64
        self.trial["entry"]["origin"] = None
        self.assertIsNone(self.result()["delivered"])
        self.trial.update(launch("b"))
        self.assertIsNone(self.result()["delivered"])

    def test_invalid_receipt_is_not_a_missing_observation(self):
        entry = self.trial["entry"]
        for row, key, value in (
                (self.trial, "snapshot", "malformed"), (self.trial, "assignment", {}),
                (entry, "entered_at", "105"), (entry, "entered_at", True),
                (entry, "scope", 0), (entry["origin"], "assignment", "A" * 64),
                (self.trial["selected"], "cached_at", 110)):
            original = row[key]
            row[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                assess(self.data, "p0")
            row[key] = original

    def test_null_optional_observations_are_unknown(self):
        self.trial["check"]["observed"] = None
        self.assertIsNone(self.result()["retained"])
        self.trial.update(actions=None, check=None, entry=None, selected=None, snapshot=None)
        self.assertEqual(self.result(), dict(trial=1, delivered=None, cited=True,
                                             applied=None, retained=None, reverted=None))

    def test_conflicting_assignments_cannot_hide_an_author(self):
        assignment = self.data["memory"][0]
        self.data["memory"].extend([dict(assignment, id=name, attempt="u", worker=name)
                                    for name in ("reviewer", "other")])
        with self.assertRaises(ValueError):
            assess(self.data, "p0")

    def test_cli_private_round_trip_and_fixed_errors(self):
        with tempfile.TemporaryDirectory() as home:
            target = Path(home) / "bundle"
            source = Path(home) / "source"

            def run():
                return subprocess.run(
                    [sys.executable, "-m", "integrations.exograph.outcomes", "--project", "p0",
                     "--input", str(source), "--export", str(target)],
                    env={"HOME": home}, capture_output=True, timeout=5)

            source.write_text(json.dumps(self.data))
            result = run()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), [self.result()])
            self.assertEqual(target.stat().st_mode & 0o077, 0)
            raw = target.read_text()
            self.assertEqual(audit.build(json.loads(raw)["p0"], 0, 10, 10)["summary"], self.summary)
            for private in ("limit-r2", "reader", "pool-choice", "large", self.trial["assignment"]):
                self.assertNotIn(private, raw + result.stdout.decode())
            self.assertEqual(run().returncode, 2)
            self.assertEqual(raw, target.read_text())
            target.unlink()
            for case in (dict(self.data, project="p1"), dict(self.data, extra="untrusted"),
                         dict(self.data, trials=[dict(self.trial, assignment=float("nan"))]),
                         dict(self.data, trials=[dict(self.trial, snapshot="malformed")]),
                         dict(self.data, trials=[self.trial, self.trial])):
                source.write_text(json.dumps(case))
                result = run()
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, b"")
                self.assertEqual(result.stderr, b"Invalid arguments, evidence or output path. See --help.\n")
                self.assertFalse(target.exists())
