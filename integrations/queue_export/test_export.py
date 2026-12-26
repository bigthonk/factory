"""Offline adapter and unchanged refill planner, with two independent repositories."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from dispatcher.plan import SAMPLE
from integrations.queue_export.example import example
from integrations.queue_export.export import export, SOURCES
from scheduling.refill.report import preview


APPLE, BERRY = "demo/apple", "demo/berry"


class Reconciliation(unittest.TestCase):
    def setUp(self):
        self.bundle = example()
        self.apple = self.bundle["projects"][APPLE]
        self.dispatcher = self.apple["dispatcher"]["data"]
        self.assignments = self.apple["assignments"]["data"]
        self.prs = self.apple["prs"]["data"]

    def check_unknown(self, source, reason):
        result, audit = export(self.bundle, 60)
        reports = preview(result, 60)["projects"]
        self.assertEqual(reports[APPLE]["status"], "unknown")
        self.assertIsNone(reports[APPLE]["deficit"])
        self.assertIsNone(reports[APPLE]["inventory"])
        self.assertEqual(reports[BERRY]["deficit"], 0)
        evidence = audit["projects"][APPLE]
        self.assertEqual(evidence["problems"][source], [reason])
        self.assertIsNone(evidence["assigned_without_open_pr"])
        if source == "assignments":
            self.assertIsNone(evidence["expired"])
        if source == "queue":
            self.assertIsNone(evidence["holds"])

    def test_thirty_open_twelve_assigned(self):
        original = copy.deepcopy(self.bundle)
        result, audit = export(self.bundle, 60)
        self.assertEqual(self.bundle, original)
        self.assertEqual(result["projects"][APPLE]["observed"], dict(queue=60, dispatcher=58))
        evidence = audit["projects"][APPLE]
        self.assertEqual(evidence["observed"], dict(queue=60, dispatcher=59, assignments=60, prs=58))
        self.assertEqual(evidence["assigned_without_open_pr"], [f"work-{n:02}" for n in range(2, 12)])
        self.assertEqual(evidence["holds"], {"work-12": "blocked", "work-13": "umbrella"})
        self.assertEqual(evidence["expired"], [self.assignments[-1]])
        reports = preview(result, 60)["projects"]
        stock = reports[APPLE]["inventory"]
        self.assertEqual((stock["open"], stock["claimed"], stock["ready"],
                          stock["independent"], reports[APPLE]["deficit"]), (30, 12, 15, 15, 15))
        self.assertIn("work-15", stock["independent_issues"])
        for number, reason in [(11, "already_claimed"), (12, "blocked"),
                               (13, "umbrella"), (14, "conflicts_with_claim")]:
            self.assertEqual(stock["excluded"][f"work-{number}"]["reasons"], [reason])
        self.assertEqual(reports[BERRY]["inventory"]["ready"], 30)
        self.assertEqual(reports[BERRY]["deficit"], 0)
        self.assignments.reverse()
        self.prs.reverse()
        self.assertEqual(export(self.bundle, 60)[0], result)

    def test_union_preserves_individual_claims_and_blocks_every_scope(self):
        self.dispatcher["claims"].append(dict(issue="work-00", reads=["parts/16"], writes=[]))
        self.assignments.append(dict(issue="work-00", id="other", expires=61,
                                     reads=[], writes=["parts/17"]))
        self.prs.append(dict(issue="work-00", id="third", reads=["parts/18"], writes=[]))
        result, audit = export(self.bundle, 60)
        rows = audit["projects"][APPLE]["claims"]["work-00"]
        self.assertEqual([r["source"] for r in rows],
                         ["dispatcher", "assignments", "assignments", "prs", "prs"])
        self.assertEqual([r.get("id") for r in rows], [None, "attempt-0", "other", "change-a", "third"])
        claims = result["projects"][APPLE]["dispatcher"]["claims"]
        self.assertEqual(len(claims), 12)
        self.assertEqual(claims[0], dict(issue="work-00", reads=["parts/16", "parts/18"],
                                        writes=["parts/0", "parts/14", "parts/17"]))
        excluded = preview(result, 60)["projects"][APPLE]["inventory"]["excluded"]
        for n in (14, 16, 17, 18):
            self.assertEqual(excluded[f"work-{n}"]["reasons"], ["conflicts_with_claim"])

    def test_expiry_cannot_release_an_open_pr_or_external_claim(self):
        self.prs.append(dict(id="retained", issue="work-15", reads=[], writes=["parts/15"]))
        self.assignments.append(dict(id="away", issue="external", expires=61,
                                     reads=["parts/20"], writes=[]))
        result, _ = export(self.bundle, 60)
        stock = preview(result, 60)["projects"][APPLE]["inventory"]
        self.assertEqual(stock["excluded"]["work-15"]["category"], "claimed")
        self.assertEqual(stock["excluded"]["work-20"]["category"], "blocked")

    def test_verified_empty_sources_and_real_dispatcher_format(self):
        snapshot = json.loads(SAMPLE.read_text(encoding="utf-8"))
        self.apple["dispatcher"]["data"] = snapshot
        self.apple["queue"]["data"] = {row["issue"]: "approved" for row in snapshot["tasks"]}
        self.assignments.clear()
        self.prs.clear()
        result, audit = export(self.bundle, 60)
        self.assertEqual(audit["projects"][APPLE]["assigned_without_open_pr"], ["payments-api"])
        self.assertEqual(preview(result, 60)["projects"][APPLE]["deficit"], 26)
        self.apple["queue"]["data"].clear()
        result, _ = export(self.bundle, 60)
        self.assertEqual(preview(result, 60)["projects"][APPLE]["deficit"], 30)

    def test_no_inference_from_incomplete_coverage(self):
        for name in SOURCES:
            saved = self.apple.pop(name)
            with self.subTest(name=name, omitted=True):
                self.check_unknown(name, "missing")
            for source, reason in [(None, "missing"), (dict(saved, data=None), "missing"),
                                   (dict(saved, complete=False), "partial"),
                                   (dict(saved, observed=None), "missing"),
                                   (dict(saved, observed=56), "stale"),
                                   (dict(saved, observed=61), "future")]:
                with self.subTest(name=name, reason=reason):
                    self.apple[name] = source
                    self.check_unknown(name, reason)
            self.apple[name] = saved

    def test_export_retains_the_oldest_age_as_time_advances(self):
        result, _ = export(self.bundle, 60)
        self.assertEqual(preview(result, 61)["projects"][APPLE]["deficit"], 15)
        self.assertIsNone(preview(result, 62)["projects"][APPLE]["deficit"])

    def test_invalid_disposition_even_when_queue_is_unusable(self):
        queue = self.apple["queue"]
        queue["data"]["work-00"] = "unknown"
        for minute in (56, 61, None):
            queue["observed"] = minute
            with self.subTest(minute=minute), self.assertRaises(ValueError):
                export(self.bundle, 60)

    def test_partial_sources_preserve_witnesses_and_validate_scopes(self):
        self.apple["assignments"]["complete"] = False
        self.apple["prs"].update(complete=False, observed=56)
        result, audit = export(self.bundle, 60)
        self.assertIsNone(result["projects"][APPLE]["dispatcher"])
        evidence = audit["projects"][APPLE]
        self.assertEqual(evidence["problems"], dict(assignments=["partial"], prs=["partial", "stale"]))
        self.assertEqual(evidence["claims"]["work-00"],
                         [dict(self.assignments[0], source="assignments"),
                          dict(self.prs[0], source="prs")])
        self.prs[0]["writes"] = ["../outside"]
        with self.assertRaises(ValueError):
            export(self.bundle, 60)

    def test_claims_do_not_hide_other_holds_in_the_audit(self):
        self.apple["queue"]["data"]["work-00"] = "approval_required"
        result, audit = export(self.bundle, 60)
        excluded = preview(result, 60)["projects"][APPLE]["inventory"]["excluded"]
        self.assertEqual(excluded["work-00"]["category"], "claimed")
        self.assertEqual(audit["projects"][APPLE]["holds"]["work-00"], "approval_required")

    def test_gaps_stay_unknown_even_with_another_witness(self):
        self.prs[0]["writes"] = []
        self.check_unknown("prs", "missing_scope")
        self.prs.clear()
        self.dispatcher["claims"] = None
        self.check_unknown("dispatcher", "missing_collections")

    def test_pr_and_verified_completion_disagree(self):
        self.dispatcher["completed"].append("other")
        self.prs.append(dict(id="open", issue="other", reads=[], writes=["parts/20"]))
        self.check_unknown("dispatcher", "claimed_and_completed")

    def test_malformed_snapshots_fail_closed(self):
        for row, key, bad in [(self.apple["prs"], "complete", 1),
                              (self.assignments[0], "expires", False),
                              (self.prs[0], "writes", ["../outside"]),
                              (self.apple["queue"]["data"], "work-01", "unknown")]:
            saved = row[key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                row[key] = bad
                export(self.bundle, 60)
            row[key] = saved


class Command(unittest.TestCase):
    def test_local_files_feed_the_stock_cli_and_reject_overwrites(self):
        with TemporaryDirectory() as home:
            def run(module, *args):
                return subprocess.run([sys.executable, "-m", module, *args], text=True,
                                      capture_output=True, env=dict(os.environ, HOME=home))

            bundle, audit, output = [Path(home) / f for f in ("bundle", "audit", "export")]
            source = json.dumps(example())
            bundle.write_text(source, encoding="utf-8")
            args = ("integrations.queue_export", bundle, "--minute", "60", "--audit", audit)
            adapted = run(*args)
            self.assertEqual(adapted.returncode, 0, adapted.stderr)
            self.assertEqual(bundle.read_text(encoding="utf-8"), source)
            self.assertEqual(json.loads(audit.read_text(encoding="utf-8"))["minute"], 60)
            self.assertEqual(audit.stat().st_mode & 0o077, 0)
            output.write_text(adapted.stdout, encoding="utf-8")
            planned = run("scheduling.refill", output, "--minute", "60", "--json")
            self.assertEqual(planned.returncode, 0, planned.stderr)
            self.assertEqual(json.loads(planned.stdout)["projects"][APPLE]["deficit"], 15)
            again = run(*args)
            self.assertEqual((again.returncode, again.stdout), (2, ""))
            audit.unlink()
            bundle.write_text('{"projects": {}, "projects": {}}', encoding="utf-8")
            invalid = run(*args)
            self.assertEqual((invalid.returncode, invalid.stdout), (2, ""))
            self.assertFalse(audit.exists())
