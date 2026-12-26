import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from integrations.exograph.audit_export import record_delivery
from integrations.exograph.audit_export.demo import act
from integrations.exograph.audit_export.export import FIXTURE, assemble
from metrics.handoff_audit import audit

MODULE = "integrations.exograph.audit_export"
OBSERVATIONS = Path(__file__).with_name("observations.jsonl")
WINDOW = ("--start", "0", "--end", "61")
DEMO = ("--project", "p0", "--fixture", *WINDOW)
DELIVERY = dict(project="p0", issue="7", attempt="7:2", minute=12,
                writer="agent:writer-a", evidence="handoff:3626560464392806", delivered=True)


def read(path):
    return list(map(json.loads, path.read_text().splitlines()))


def write(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def rate(positive, observed):
    return dict(positive=positive, observed=observed, missing=4 - observed)


class Export(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name)
        env = patch.dict(os.environ, HOME=home.name)
        env.start()
        self.addCleanup(env.stop)
        self.delivery = self.root / "delivery"
        self.job = self.root / "job"
        self.mem = self.root / "memory"
        self.facts = self.root / "observations"
        self.out = self.root / "bundle"
        self.options = dict(project="p0", start=0, end=61, as_of=61, fixture=True)

    def run_module(self, module, *args, status=0):
        result = subprocess.run([sys.executable, "-m", module, *args], capture_output=True, text=True)
        self.assertEqual(result.returncode, status, result.stderr)
        if status:
            self.assertEqual(result.stdout, "")
            self.assertNotIn("Traceback", result.stderr)
            return result.stderr
        self.assertEqual(result.stderr, "")
        return result.stdout

    def sample(self, **kwargs):
        return assemble(**dict(self.options, **kwargs))

    def test_unmodified_fixture_then_actual_delivery_then_contradictory_use(self):
        raw = dict(events=read(FIXTURE / "job.jsonl"), memory=read(FIXTURE / "memory.jsonl"))
        baseline = json.loads(self.run_module(MODULE, *DEMO, "--export", self.root / "base"))
        self.assertEqual(baseline["audit"], audit.aggregate(audit.build(raw, 0, 61, 61)))
        self.assertEqual(baseline["missing_sources"], ["observations", "receipts"])
        expected = dict(available=rate(4, 4), delivered=rate(0, 0), opened=rate(2, 4),
                        cited=rate(1, 4), used=rate(0, 0), verified=rate(0, 0))
        self.assertEqual(baseline["audit"]["stages"], expected)
        for _ in range(2):
            self.run_module(MODULE + ".demo", "--receipts", self.delivery)
        self.assertEqual(len(read(self.delivery)), 4)
        _, delivered = self.sample(receipts=self.delivery)
        expected["delivered"] = rate(2, 2)
        self.assertEqual(delivered["audit"]["stages"], expected)
        measured = json.loads(self.run_module(MODULE, *DEMO, "--receipts", self.delivery,
                                              "--observations", OBSERVATIONS, "--export", self.out))
        self.assertEqual(measured["sources"], dict(job=32, memory=38, observations=2, receipts=2))
        self.assertEqual(measured["missing_sources"], [])
        expected.update(used=rate(1, 2), verified=rate(1, 2))
        self.assertEqual(measured["audit"]["stages"], expected)
        for result in (baseline, delivered, measured):
            self.assertEqual([result["audit"][k] for k in ("issues", "attempts", "handoffs")],
                             [2, 4, 4])
        report = json.loads(self.run_module("metrics.handoff_audit", "--export", self.out,
                                            "--project", "p0", *WINDOW))
        self.assertEqual(measured["audit"], audit.aggregate(report))
        _, second, third = report["issues"][0]["attempts"]
        cited, uncited = second["handoffs"][0], third["handoffs"][0]
        self.assertTrue(cited["cited"] and cited["unused"])
        self.assertFalse(uncited["cited"])
        self.assertTrue(uncited["used"] and uncited["verified"])
        self.assertEqual(self.out.stat().st_mode & 0o077, 0)

    def test_opt_in_only_sent_lines_no_lookup_or_text(self):
        source = DELIVERY["evidence"]
        found = dict(brief=json.dumps(dict(source=source, kind="handoff", topic="canary", value="canary")),
                     found=[dict(source=source, author=DELIVERY["writer"]),
                            dict(source="canary", author="other")])
        args = dict(project="p0", issue="7", attempt="7:2", minute=12)
        self.assertEqual(act({}, found, **args), act({}, found, path=self.delivery, **args))
        self.assertEqual(len(read(self.delivery)), 1)
        self.assertNotIn("canary", self.delivery.read_text())
        self.assertEqual(self.delivery.stat().st_mode & 0o077, 0)
        record_delivery(None, **DELIVERY)
        with self.assertRaises(ValueError):
            record_delivery(self.delivery, **dict(DELIVERY, delivered=1))
        self.assertEqual(len(read(self.delivery)), 1)

    def test_negative_receipt_does_not_override_open(self):
        record_delivery(self.delivery, **dict(DELIVERY, delivered=False))
        _, result = self.sample(receipts=self.delivery)
        self.assertEqual(result["audit"]["stages"]["delivered"], rate(0, 1))
        self.assertEqual(result["audit"]["stages"]["opened"], rate(2, 4))
        self.assertEqual(result["audit"]["handoff_failures"]["delivery_miss"], rate(0, 0))

    def test_conflicts_and_delivery_outside_attempt_fail_closed(self):
        for change in (dict(delivered=False), dict(writer="other"), dict(minute=11), dict(minute=24)):
            self.delivery.unlink(missing_ok=True)
            if "minute" not in change:
                record_delivery(self.delivery, **DELIVERY)
            record_delivery(self.delivery, **dict(DELIVERY, **change))
            with self.assertRaises(ValueError):
                self.sample(receipts=self.delivery)
        self.delivery.unlink()
        record_delivery(self.delivery, **dict(DELIVERY, writer="other"))
        with self.assertRaises(ValueError):
            self.sample(observations=OBSERVATIONS, receipts=self.delivery)
        write(self.facts, [dict(read(OBSERVATIONS)[0], delivered=True)])
        with self.assertRaises(ValueError):
            self.sample(observations=self.facts)

    def test_duplicate_cannot_hide_bad_timing(self):
        record_delivery(self.delivery, **DELIVERY)
        record_delivery(self.delivery, **dict(DELIVERY, minute=24))
        with self.assertRaises(ValueError):
            self.sample(receipts=self.delivery)

    def test_clip_continuing_work_but_keep_same_minute_repair(self):
        events = [
            dict(kind="started", minute=12, attempt="7:2"),
            dict(kind="landed", minute=17, change="first"),
            dict(kind="accepted", minute=17, changes=["first"]),
            dict(kind="reopened", minute=17),
            dict(kind="started", minute=17, attempt="7:3"),
            dict(kind="stopped", minute=23, attempt="7:2"),
            dict(kind="stopped", minute=24, attempt="7:3"),
        ]
        write(self.job, [dict(row, id=str(i), project="p1", issue="7")
                         for i, row in enumerate(events)])
        for attempt in ("7:2", "7:3"):
            record_delivery(self.delivery, **dict(DELIVERY, project="p1", attempt=attempt, minute=18))
        bundle, result = self.sample(project="p1", fixture=False, job=self.job, receipts=self.delivery)
        self.assertEqual(result["audit"]["attempts"], 1)
        self.assertEqual(result["sources"]["receipts"], 1)
        self.assertEqual(bundle["p1"]["audit"][0]["attempt"], read(self.delivery)[1]["attempt"])

    def test_invalid_cutoff_before_loading_files(self):
        error = self.run_module(MODULE, *DEMO, "--as-of", "-1", "--export", self.out, status=2)
        self.assertIn("Invalid arguments", error)
        self.assertFalse(self.out.exists())

    def test_independence_and_positive_use_require_explicit_links(self):
        row = read(OBSERVATIONS)[1]
        action = row["actions"][0]
        for check in (None, dict(by="agent:writer-a", minute=37, retained=True),
                      dict(by="agent:writer-b", minute=37, retained=True),
                      dict(by="other", minute=35, retained=True)):
            action.pop("check", None)
            if check:
                action["check"] = check
            write(self.facts, [row])
            _, counts = self.sample(observations=self.facts)
            stages = counts["audit"]["stages"]
            self.assertEqual(stages["used"], rate(1, 1))
            self.assertEqual(stages["verified"], rate(0, 0))
            self.assertEqual(stages["delivered"], rate(0, 0))
        action["check"].update(minute=37, retained=False)
        write(self.facts, [row])
        self.assertEqual(self.sample(observations=self.facts)[1]["audit"]["stages"]["verified"],
                         rate(0, 1))

    def test_failed_attempt_outcome_and_duplicate_sources(self):
        jobs = [dict(e, project="p1", captured=e["minute"]) for e in read(FIXTURE / "job.jsonl")]
        mem = [dict(e, project="p1") for e in read(FIXTURE / "memory.jsonl")]
        write(self.job, jobs + jobs)
        write(self.mem, mem + mem)
        failed = dict(project="p1", issue="7", attempt="7:1", kind="outcome", failed=True,
                      id="first", minute=10)
        write(self.facts, [failed, failed])
        record_delivery(self.delivery, **dict(DELIVERY, project="p1"))
        result = json.loads(self.run_module(MODULE, "--project", "p1", "--job", self.job, *WINDOW,
                                            "--memory", self.mem, "--observations", self.facts,
                                            "--receipts", self.delivery, "--export", self.out))
        self.assertEqual(result["sources"], dict(job=32, memory=38, observations=1, receipts=1))
        self.assertEqual(result["audit"]["attempt_failures"]["failed"], rate(1, 1))
        self.assertEqual(result["audit"]["stages"]["delivered"], rate(1, 1))
        self.assertEqual(result["audit"]["attempts"], 4)
        write(self.facts, [failed, dict(failed, failed=False)])
        with self.assertRaises(ValueError):
            self.sample(fixture=False, project="p1", job=self.job, observations=self.facts)

    def test_missing_inputs_and_no_overwrite(self):
        args = ("--project", "p1", "--job", self.job, *WINDOW, "--export", self.out)
        self.assertIn("job", self.run_module(MODULE, *args, status=2))
        self.job.touch()
        self.assertIn("job", self.run_module(MODULE, *args, status=2))
        self.assertFalse(self.out.exists())
        write(self.job, [dict(e, project="p1") for e in read(FIXTURE / "job.jsonl")])
        self.assertIn("memory", self.run_module(MODULE, *args, "--memory", self.mem, status=2))
        self.mem.touch()
        result = json.loads(self.run_module(MODULE, *args, "--memory", self.mem))
        self.assertEqual(result["missing_sources"], ["memory", "observations", "receipts"])
        self.assertEqual(result["audit"]["attempts"], 4)
        self.assertEqual(result["audit"]["handoffs"], 0)
        self.assertEqual(result["audit"]["attempt_failures"]["failed"], rate(0, 0))
        original = self.out.read_bytes()
        self.run_module(MODULE, *DEMO, "--export", self.out, status=2)
        self.assertEqual(self.out.read_bytes(), original)

    def test_no_unscoped_or_cross_project_join_even_after_cutoff(self):
        write(self.job, read(FIXTURE / "job.jsonl"))
        args = dict(project="p1", fixture=False, job=self.job)
        with self.assertRaises(ValueError):
            self.sample(**args)
        write(self.job, [dict(e, project="p1") for e in read(FIXTURE / "job.jsonl")])
        write(self.mem, [dict(read(FIXTURE / "memory.jsonl")[0], project="p2", captured=99)])
        with self.assertRaises(ValueError):
            self.sample(**args, memory_log=self.mem)
        with self.assertRaises(ValueError):
            self.sample(**args, observations=OBSERVATIONS)
        record_delivery(self.delivery, **DELIVERY)
        with self.assertRaises(ValueError):
            self.sample(**args, receipts=self.delivery)
        with self.assertRaises(ValueError):
            self.sample(project="p1")

    def test_late_capture_does_not_hide_an_earlier_stage(self):
        record_delivery(self.delivery, **dict(DELIVERY, captured=65))
        record_delivery(self.delivery, **DELIVERY)
        write(self.facts, [dict(read(OBSERVATIONS)[0], captured=70)])
        for cutoff, observed in ((61, 0), (70, 1)):
            _, result = self.sample(receipts=self.delivery, observations=self.facts, as_of=cutoff)
            stages = result["audit"]["stages"]
            self.assertEqual(stages["delivered"], rate(1, 1))
            self.assertEqual(stages["used"], rate(0, observed))

    def test_redaction_and_rejection_do_not_echo_canaries(self):
        marker = "canary"
        row = read(OBSERVATIONS)[1]
        action = row["actions"][0]
        action["check"]["by"] = marker
        action["id"] = "https://example.invalid/canary"
        row.update(id=marker, request="m21")
        write(self.facts, [row])
        record_delivery(self.delivery, **dict(DELIVERY, writer=marker))
        output = self.run_module(MODULE, *DEMO, "--observations", self.facts, "--export", self.out)
        text = output + self.out.read_text() + self.delivery.read_text()
        for raw in (marker, "https://", "agent:", "pull-13", "handoff:", "sample-model"):
            self.assertNotIn(raw, text)
        self.assertEqual(json.loads(output)["audit"]["project_gaps"]["unresolved_requests"], 0)
        self.out.unlink()
        action["check"]["extra"] = marker
        write(self.facts, [row])
        for args in (("--observations", self.facts), ("--receipts", self.root / marker),
                     ("--" + marker,)):
            error = self.run_module(MODULE, *DEMO, "--export", self.out, *args, status=2)
            self.assertNotIn(marker, error)
            self.assertFalse(self.out.exists())
