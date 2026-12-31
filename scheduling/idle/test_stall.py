"""Synthetic dispatch explanations using the actual export and refill adapters."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from integrations.queue_export.example import example
from integrations.queue_export.export import export
from scheduling.refill import report as refill
from scheduling.idle.stall import explain, render


APPLE, BERRY = "demo/apple", "demo/berry"
SAMPLE = Path(__file__).with_name("observations.json")


class Stall(unittest.TestCase):
    def setUp(self):
        self.bundle = example()
        self.data = json.loads(SAMPLE.read_text(encoding="utf-8"))
        self.processes = self.data["processes"]["data"]
        self.capacity = self.data["capacity"]["data"]

    def report(self):
        return explain(export(self.bundle, 60)[0], self.data, 60)

    def release(self, name):
        self.processes[name] = dict(role="idle")
        self.capacity["pressure"]["build_slots"] += 1

    def test_full_despite_quiet_log_and_eligible_queue(self):
        source, _ = export(self.bundle, 60)
        before = deepcopy((source, self.data))
        report = explain(source, self.data, 60)
        self.assertEqual(before, (source, self.data))
        self.assertEqual(report["status"], "healthy_saturation")
        self.assertEqual(report["roles"], dict(implementation=1, checks=1, review=1))
        self.assertIs(type(report["roles"]), dict)
        self.assertEqual(report["projects"][APPLE]["latest_assignment"], 6)
        self.assertIn("54 min ago", "\n".join(render(report)))
        stock = refill.preview(source, 60)["projects"]
        for key in stock:
            for ours, theirs in (("eligible", "ready"), ("independent", "independent"),
                                 ("claimed", "claimed")):
                self.assertEqual(report["projects"][key][ours], stock[key]["inventory"][theirs])
        self.assertEqual(report["eligible"], 45)
        self.assertEqual(report["eligible"], sum(p["inventory"]["ready"] for p in stock.values()))

    def test_failed_timer_and_missing_heartbeat_are_different(self):
        self.release("first")
        self.data["intake"]["data"] = False
        report = self.report()
        self.assertEqual(report["status"], "blocked_intake")
        self.assertNotIn("options", report["slots"]["first"])
        for source in (None, dict(observed=56, complete=True, data=False),
                       dict(observed=60, complete=False, data=False)):
            self.data["intake"] = source
            report = self.report()
            self.assertEqual(report["status"], "stale_snapshot")
            self.assertIsNone(report["intake_ok"])

    def test_stale_processes_do_not_imply_vacancies_or_saturation(self):
        for minute, why in ((56, "stale"), (None, "missing"), (61, "future")):
            self.data["processes"]["observed"] = minute
            result = self.report()
            self.assertEqual(result["status"], "stale_snapshot")
            self.assertEqual(result["unknowns"]["processes"], why)
            self.assertIsNone(result["slots"])
        self.data["processes"]["observed"] = 60
        del self.processes["first"]
        self.assertIsNone(self.report()["roles"])
        self.data["processes"]["complete"] = False
        self.assertEqual(self.report()["unknowns"]["processes"], "partial")

    def test_adjudication_holds_slot_even_without_a_running_build(self):
        self.processes["first"]["role"] = "adjudication"
        report = self.report()
        self.assertEqual(report["status"], "awaiting_adjudication")
        self.assertEqual(report["roles"]["adjudication"], 1)
        self.assertNotIn("options", report["slots"]["first"])
        self.bundle["projects"][APPLE]["assignments"]["data"][2]["expires"] = 60
        result = self.report()
        self.assertEqual(result["status"], "stale_snapshot")
        self.assertIn("without matching claim", result["unknowns"]["processes"])

    def test_borrower_return_and_home_precedence(self):
        before = self.report()["slots"]["first"]
        self.assertEqual((before["home"], before["project"]), (BERRY, APPLE))
        self.release("first")
        result = self.report()
        self.assertEqual(result["status"], "unused_eligible_capacity")
        self.assertEqual(result["slots"]["first"]["options"],
                         [dict(project=BERRY, issue="work-00", borrow=False)])
        self.capacity["routes"][APPLE]["providers"].append("pine")
        self.assertEqual(result["slots"]["first"]["options"],
                         self.report()["slots"]["first"]["options"])

    def test_borrow_only_with_permission_and_idle_planner_admission(self):
        self.release("second")
        slot = self.capacity["slots"]["second"]
        def second():
            return self.report()["slots"]["second"]
        self.assertEqual(second()["options"], [dict(project=BERRY, issue="work-00", borrow=True)])
        slot["borrowers"] = []
        self.assertEqual(second()["options"], [])
        slot["borrowers"] = [BERRY]
        self.capacity["pressure"]["reviewers_free"] = 0
        self.assertEqual(second()["reason"], "reviewers_busy")
        self.capacity["pressure"]["reviewers_free"] = 1
        self.capacity["pools"]["shared"]["remaining"] = 1
        self.assertEqual(second()["reason"], "quota")
        self.assertEqual(self.report()["status"], "no_eligible_capacity")
        self.capacity["pools"]["shared"]["remaining"] = None
        self.assertIsNone(second()["options"])
        self.assertEqual(self.report()["status"], "stale_snapshot")
        del self.capacity["permitted"]["pine"]
        self.assertEqual(second()["reason"], "spend_denied")

    def test_claimed_held_and_over_budget_are_not_choices(self):
        self.release("third")
        apple = self.bundle["projects"][APPLE]
        self.assertEqual(self.report()["slots"]["third"]["options"],
                         [dict(project=APPLE, issue="work-15", borrow=False)])
        apple["dispatcher"]["data"]["budget_remaining"] = 0
        report = self.report()
        self.assertEqual(report["eligible"], 30)
        self.assertEqual(report["slots"]["third"]["options"], [])

    def test_partial_export_does_not_become_zero(self):
        self.release("first")
        self.bundle["projects"][BERRY]["assignments"]["complete"] = False
        result = self.report()
        self.assertEqual(result["status"], "stale_snapshot")
        self.assertIsNone(result["eligible"])
        self.assertEqual(result["projects"][APPLE]["eligible"], 15)
        self.assertIsNone(result["projects"][BERRY]["eligible"])
        self.assertNotIn("options", result["slots"]["first"])

    def test_missing_history_vs_no_starts(self):
        self.assertIn("none in 61 min window", "\n".join(render(self.report())))
        del self.data["history"]
        self.assertIn("latest assignment unknown (missing)", "\n".join(render(self.report())))

    def test_unavailable_claims_cannot_disprove_occupancy(self):
        self.bundle["projects"][APPLE]["prs"]["complete"] = False
        result = self.report()
        self.assertEqual(result["unknowns"], {APPLE: {"dispatcher": "missing"}})
        self.assertIn("Unknown demo/apple (dispatcher missing)", list(render(result)))
        for missing in (True, False):
            source, _ = export(example(), 60)
            project = source["projects"][APPLE]
            if missing:
                project["dispatcher"]["claims"] = None
            else:
                project["observed"]["dispatcher"] = 56
                self.processes["first"]["issue"] = "work-15"
            result = explain(source, self.data, 60)
            self.assertEqual(result["status"], "stale_snapshot")
            self.assertNotIn("processes", result["unknowns"])

    def test_validate_capacity_even_when_full_or_missing_processes(self):
        for key, invalid in (("pressure", "invalid"), ("permitted", {"pine": "absent"}),
                             ("pools", {"shared": {"remaining": -1}}), ("routes", 123),
                             ("routes", {"demo/typo": None}),
                             ("routes", {APPLE: None, BERRY: dict(providers=[], turns=-5)})):
            with self.subTest(key=key, invalid=invalid):
                data = deepcopy(self.data)
                data["capacity"]["data"][key] = invalid
                with self.assertRaises(ValueError):
                    explain(export(self.bundle, 60)[0], data, 60)
        self.data["processes"] = None
        self.capacity["slots"]["first"]["home"] = [APPLE]
        with self.assertRaises(ValueError):
            self.report()
        self.capacity["slots"]["first"] = "invalid"
        with self.assertRaises(ValueError):
            self.report()

    def test_unknown_route_vs_denied(self):
        self.release("first")
        routes = self.capacity["routes"]
        routes[BERRY] = dict(providers=[], turns=1)
        self.assertEqual(self.report()["slots"]["first"]["options"], [])
        routes[BERRY] = None
        self.assertEqual(self.report()["status"], "stale_snapshot")
        del routes[BERRY]
        self.assertEqual(self.report()["unknowns"]["routes"], "incomplete coverage")

    def test_cli_reads_export_in_isolated_home_and_redacts_errors(self):
        with tempfile.TemporaryDirectory() as home:
            source = Path(home) / "queue.json"
            inputs = Path(home) / "observations.json"
            source.write_text(json.dumps(export(self.bundle, 60)[0]), encoding="utf-8")
            inputs.write_bytes(SAMPLE.read_bytes())
            def run(*args):
                return subprocess.run([sys.executable, "-B", "-m", "scheduling.idle.stall",
                                       str(source), str(inputs), "--minute", "60", *args],
                                      env={"HOME": home}, capture_output=True, text=True)
            before = source.read_bytes()
            self.assertEqual(json.loads(run("--json").stdout), self.report())
            self.assertIn("healthy_saturation", run().stdout)
            self.assertEqual(source.read_bytes(), before)
            self.assertEqual(inputs.read_bytes(), SAMPLE.read_bytes())
            self.assertEqual(set(Path(home).iterdir()), {source, inputs})
            self.capacity["pressure"] = "invalid"
            inputs.write_text(json.dumps(self.data), encoding="utf-8")
            self.assertEqual(run().returncode, 2)
            inputs.write_text('{"opaque":1,"opaque":2}', encoding="utf-8")
            bad = run()
            self.assertEqual(bad.returncode, 2)
            self.assertEqual(bad.stdout, "")
            self.assertNotIn("opaque", bad.stderr)
            self.assertNotIn(home, bad.stderr)
