import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from metrics.handoff_audit.audit import LOSSES, PROBLEMS, STAGES, aggregate, build
from metrics.handoff_audit.inputs import load
from metrics.handoff_audit.synthetic import scenario
from metrics.memory import report as memory

SAMPLE = Path(__file__).with_name("sample.json")


def report(data):
    return build(data, 0, 13, 13)


def pair(data):
    return report(data)["issues"][0]["attempts"][1]["handoffs"][0]


def fixture(folder, events):
    return {k: [e for _, e in memory.load(Path(folder) / file, k)]
            for k, file in (("memory", "memory.jsonl"), ("events", events))}


class History(unittest.TestCase):
    def setUp(self):
        self.data = load(SAMPLE, "demo")
        self.events = self.data["events"]

    def test_replacement_retry_late_bill_and_reversal(self):
        result = build(self.data, 10, 11, 12)
        counts = result["summary"]
        self.assertEqual((counts["issues"], counts["attempts"], counts["reopened"]), (1, 2, 1))
        self.assertEqual(counts["per_issue"]["elapsed_minutes"]["total"], 10)
        self.assertEqual(counts["per_issue"]["retries"]["total"], 1)
        self.assertEqual(counts["per_attempt"]["review_rework"]["total"], 1)
        self.assertEqual(counts["per_attempt"]["actual"],
                         dict(recorded=1, missing=1, total=50000, median=50000))
        self.assertEqual(result["examples"]["failed"], [1, 1])
        self.assertEqual(result["examples"]["stale_after_read"], [1, 2, 1])
        self.assertEqual(build(self.data, 0, 10, 13)["issues"], [])

    def test_capture_cutoff_reordering_and_duplicates(self):
        self.events[7]["captured"] = 13
        self.events.append(self.events[7].copy())
        self.events.reverse()
        self.assertEqual(build(self.data, 0, 11, 12)["issues"], [])
        self.assertEqual(build(self.data, 0, 11, 13)["summary"]["issues"], 1)
        self.events[0]["minute"] = 9
        with self.assertRaises(ValueError):
            report(self.data)

    def test_stack_and_reopen_in_landing_minute(self):
        landing = self.events[6]
        landing["into"] = "parent"
        self.events.append(dict(id="parent", kind="landed", change="parent", issue="carrier", minute=12))
        self.assertFalse(report(self.data)["issues"])  # reopen precedes arrival
        self.events[-2:] = reversed(self.events[-2:])
        self.assertEqual(build(self.data, 12, 13, 13)["summary"]["reopened"], 1)

    def test_no_resampling_at_reacceptance(self):
        self.events.append(dict(self.events[7], minute=13, id="again"))
        self.assertEqual(build(self.data, 12, 14, 14)["issues"], [])

    def test_unmeasured_in_middle_retained(self):
        for i in (9, 11):
            self.events.extend([dict(id=f"landing{i}", issue=str(i), kind="landed", minute=i, change=str(i)),
                                dict(id=f"proof{i}", issue=str(i), kind="accepted", minute=i, changes=[str(i)])])
        result = report(self.data)
        self.assertEqual([i["elapsed_minutes"] for i in result["issues"]], [None, 10, None])
        self.assertEqual(result["summary"]["per_issue"]["retries"]["missing"], 2)

    def test_missing_assignment_and_missing_start(self):
        del self.data["memory"][0]
        result = report(self.data)
        self.assertEqual(result["project_gaps"]["unjoined_memory_rows"], 5)
        self.assertEqual(result["summary"]["coverage"]["unlinked"], 1)
        self.assertEqual(aggregate(result)["project_gaps"], result["project_gaps"])
        self.assertEqual(result["summary"]["handoffs"], 0)
        del self.events[0]
        self.assertIsNone(report(self.data)["issues"][0]["elapsed_minutes"])

    def test_reconciliation_without_audit_extensions(self):
        data = fixture("integrations/exograph/reconciliation/fixtures/report", "job.jsonl")
        summary = build(data, 0, 61, 61)["summary"]
        self.assertEqual((summary["issues"], summary["attempts"], summary["handoffs"]), (2, 4, 4))
        for k in ("delivered", "used", "verified"):
            self.assertEqual(summary["stages"][k], dict(positive=0, observed=0, missing=4))
        self.assertEqual(summary["stages"]["opened"]["positive"], 2)
        self.assertEqual(summary["attempt_failures"]["lookup_outage"]["positive"], 1)
        self.assertEqual(summary["reopened"], 1)

    def test_only_exact_matches(self):
        data = fixture("metrics/memory/fixtures", "events.jsonl")
        result = build(data, 0, 53, 53)
        self.assertEqual(result["summary"]["attempts"], 6)
        self.assertEqual(len(result["matched"]), 1)
        self.assertEqual(result["matched"][0]["on"]["issues"], 2)
        for e in data["memory"]:
            if e["kind"] == "assigned" and e["memory"] == "off":
                e["model"] = "different"
        self.assertFalse(build(data, 0, 53, 53)["matched"])


class Evidence(unittest.TestCase):
    def setUp(self):
        self.data = load(SAMPLE, "demo")
        self.facts = self.data["audit"][0]
        self.action = self.facts["actions"][0]
        self.mem = self.data["memory"]

    def test_stages_and_reversal(self):
        p = pair(self.data)
        self.assertTrue(all(p[k] is True for k in STAGES))
        self.assertTrue(p["stale_after_read"])
        self.assertEqual(p["evidence"], [2, 1])
        self.assertEqual(p["audit_row"], 1)
        self.mem[-1]["minute"] = 6
        self.assertIsNone(pair(self.data)["stale_after_read"])
        self.mem[-1]["minute"] = 7
        self.assertFalse(pair(self.data)["stale_after_read"])

    def test_no_use_from_search_read_citation_or_generic_verification(self):
        self.mem.append(dict(self.mem[4], kind="verified", by="checker", id="generic"))
        del self.facts["delivered"], self.facts["actions"]
        p = pair(self.data)
        self.assertTrue(p["opened"] and p["cited"])
        for k in ("used", "verified", "delivered", "unused"):
            self.assertIsNone(p[k])
        self.facts["actions"] = []
        self.assertFalse(pair(self.data)["used"])
        self.assertTrue(pair(self.data)["unused"])

    def test_no_credit_for_rejected_change_or_dependent_check(self):
        for by in ("reader", "author"):
            self.action["check"]["by"] = by
            self.assertIsNone(pair(self.data)["verified"])
        self.action["check"]["by"] = "independent"
        self.action["check"]["minute"] = 8
        self.assertIsNone(pair(self.data)["verified"])
        self.action["check"]["minute"] = 11
        self.action["change"] = "abandoned"
        self.assertFalse(pair(self.data)["verified"])

    def test_stack_membership_follows_landing_order(self):
        events = self.data["events"]
        child = dict(id="child", minute=9, issue="other", kind="landed",
                     change="child", into="replacement")
        events.insert(6, child)
        self.action["change"] = "child"
        self.assertTrue(pair(self.data)["verified"])
        events[6], events[7] = events[7], events[6]
        self.assertFalse(pair(self.data)["verified"])

    def test_unnamed_acceptance_leaves_membership_unknown(self):
        for e in self.data["events"]:
            e.pop("change", None)
            e.pop("changes", None)
        self.assertIsNone(pair(self.data)["verified"])

    def test_unknown_status_cannot_support_a_negative(self):
        self.mem[-1]["evidence"] = []
        self.assertFalse(pair(self.data)["stale_after_read"])
        self.facts["actions"].append(dict(id="extra", minute=5, change="replacement"))
        self.assertIsNone(pair(self.data)["stale_after_read"])
        self.assertTrue(pair(self.data)["stale_action"])

    def test_post_acceptance_action_does_not_change_delivery(self):
        self.data["events"][5]["minute"] = 12
        self.facts["minute"] = 12
        self.action.pop("check")
        self.action["minute"] = 11
        self.assertFalse(pair(self.data)["used"])
        self.assertIsNone(pair(self.data)["stale_action"])

    def test_after_start_and_missing_reads(self):
        self.mem[1]["minute"] = 4
        self.mem[3]["minute"] = 9
        self.mem.pop()
        p = pair(self.data)
        self.assertIsNone(p["available"])
        self.assertIsNone(p["opened"])
        self.assertIsNone(p["stale_after_read"])
        self.assertTrue(p["stale_action"])

    def test_access_revocation_does_not_imply_retrieval_or_worker_error(self):
        data = scenario("access_denied")["demo"]
        result = report(data)
        self.assertIn("access_denied", result["examples"])
        self.assertTrue(all(pair(data)[k] is None for k in ("retrieval_miss", "unopened")))
        self.assertFalse(pair(data)["never_asked"])
        self.assertFalse(pair(data)["opened"])

    def test_no_cross_attempt_or_future_lookup(self):
        self.mem[2]["captured"] = 20
        self.facts["delivered"] = False
        self.assertIsNone(pair(self.data)["delivery_miss"])
        self.assertIsNone(pair(self.data)["never_asked"])
        self.mem.extend([dict(self.mem[0], id="first-assignment", minute=0, attempt="first"),
                         dict(self.mem[2], id="other", minute=1, captured=1, attempt="first")])
        self.facts["request"] = "other"
        self.assertIsNone(pair(self.data)["delivery_miss"])
        self.assertEqual(aggregate(report(self.data))["project_gaps"]["unresolved_requests"], 1)

    def test_worker_omission_requires_opportunity(self):
        data = scenario("never_asked")["demo"]
        self.assertTrue(pair(data)["never_asked"])
        data["audit"][1]["connected"] = False
        self.assertIsNone(pair(data)["never_asked"])
        self.assertIn("connection_failed", report(data)["examples"])
        del data["audit"][1]["connected"]
        self.assertIsNone(pair(data)["never_asked"])

    def test_prefetched_but_not_delivered(self):
        data = scenario("delivery_miss")["demo"]
        data["audit"][0]["request"] = False
        self.assertIsNone(pair(data)["never_asked"])
        self.assertTrue(pair(data)["delivery_miss"])

    def test_writer_omission_conflicts_with_return_or_delivery(self):
        data = scenario("writer_omission")["demo"]
        data["audit"][0]["delivered"] = True
        with self.assertRaises(ValueError):
            report(data)
        data["audit"][0]["delivered"] = False
        data["memory"].append(self.mem[2])
        data["memory"][-1]["id"] = "unexpected"
        with self.assertRaises(ValueError):
            report(data)

    def add_writer(self, data, minute):
        data["memory"].extend([
            dict(self.mem[0], minute=0, attempt="first", id="assignment", worker="author"),
            dict(issue="sample", attempt="first", id="write", kind="wrote", minute=minute,
                 record="decision", evidence="old")])

    def test_omission_can_be_repaired_mid_attempt(self):
        data = scenario("writer_omission")["demo"]
        self.add_writer(data, 4)
        data["memory"].append(dict(self.mem[2], id="later", minute=5))
        data["audit"][0]["delivered"] = True
        p = pair(data)
        self.assertTrue(p["writer_omission"] and p["delivered"])
        self.assertFalse(p["available"])
        self.assertEqual(p["writer_rows"], [6])
        data["memory"][-1]["minute"] = 3
        with self.assertRaises(ValueError):
            report(data)

    def test_self_written_repair_is_not_a_handoff(self):
        data = scenario("writer_omission")["demo"]
        data["memory"].extend([
            dict(issue="sample", attempt="second", id="write", kind="wrote", minute=4,
                 record="decision", evidence="old"),
            dict(self.mem[2], id="later", minute=5),
            dict(self.mem[3], id="opened", minute=5)])
        data["audit"][0]["delivered"] = True
        summary = report(data)["summary"]
        self.assertEqual(summary["coverage"]["own"], 1)
        self.assertEqual(summary["handoffs"], 0)
        del data["audit"][0]["recorded"]
        self.assertEqual(report(data)["summary"]["coverage"]["own"], 1)

    def test_omission_needs_repair_before_first_observation(self):
        for kind in ("read", "cited", "available", "verified"):
            with self.subTest(kind=kind):
                data = scenario("writer_omission")["demo"]
                event = dict(self.mem[3], id="observed", kind=kind, minute=5)
                if kind == "verified":
                    event["by"] = "checker"
                data["memory"].append(event)
                with self.assertRaises(ValueError):
                    report(data)
                self.add_writer(data, 6)
                with self.assertRaises(ValueError):
                    report(data)
                data["memory"][-1]["minute"] = 4
                self.assertTrue(pair(data)["writer_omission"])

    def test_omission_needs_repair_before_action(self):
        data = scenario("writer_omission")["demo"]
        data["audit"][0]["actions"] = [dict(id="edit", change="replacement", minute=6)]
        self.add_writer(data, 6)
        with self.assertRaises(ValueError):
            report(data)
        data["memory"][-1]["minute"] = 5
        self.assertTrue(pair(data)["used"])

    def test_successful_lookup_conflicts_with_no_connection(self):
        self.data["audit"][1]["connected"] = False
        with self.assertRaises(ValueError):
            report(self.data)

    def test_no_delivery_miss_if_opened_by_another_route(self):
        self.facts["delivered"] = False
        self.assertIsNone(pair(self.data)["delivery_miss"])
        self.assertTrue(pair(self.data)["opened"])

    def test_targeted_request_before_evidence_existed(self):
        data = scenario("retrieval_miss")["demo"]
        self.add_writer(data, 2)
        data["memory"][0]["minute"] = data["memory"][2]["minute"] = 1
        self.assertTrue(pair(data)["available"])
        self.assertIsNone(pair(data)["retrieval_miss"])

    def test_visibility_lost_before_lookup(self):
        data = scenario("retrieval_miss")["demo"]
        self.assertTrue(pair(data)["retrieval_miss"])
        data["memory"].insert(2, dict(self.mem[1], id="revoked", minute=4, evidence=[]))
        self.assertIsNone(pair(data)["retrieval_miss"])

    def test_every_failure_has_a_replay(self):
        for k in (*PROBLEMS, *LOSSES, "failed_checks", "reopened"):
            with self.subTest(k=k):
                result = report(scenario(k)["demo"])
                self.assertIn(k, result["examples"])
                self.assertNotIn("examples", aggregate(result))

    def test_bad_observations_rejected(self):
        for field, value in (("actions", {}), ("delivered", 1), ("extra", "private")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                report(dict(self.data, audit=[dict(self.facts, **{field: value})]))
        self.action["minute"] = 9
        with self.assertRaises(ValueError):
            report(self.data)


class Command(unittest.TestCase):
    def run_cli(self, payload, *args):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "private-file"
            path.write_text(payload, encoding="utf-8")
            result = subprocess.run([sys.executable, "-m", "metrics.handoff_audit", "--export", str(path),
                                     "--project", "private", "--start", "0", "--end", "13", *args],
                                    text=True, capture_output=True)
            self.assertEqual(path.read_text(encoding="utf-8"), payload)
            self.assertNotIn("private", result.stdout + result.stderr)
            return result

    def test_local_aggregate_and_reproducer(self):
        data = load(SAMPLE, "demo")
        payload = json.dumps({"decoy": data, "private": data}).replace("sample", "private")
        local = json.loads(self.run_cli(payload).stdout)
        self.assertEqual(local["summary"]["issues"], 1)
        counts = json.loads(self.run_cli(payload, "--aggregate").stdout)
        self.assertEqual(counts, aggregate(local))
        self.assertNotIn("50000", json.dumps(counts))
        replay = self.run_cli(payload, "--regression", "stale_after_read")
        self.assertIn("stale_after_read", report(json.loads(replay.stdout)["demo"])["examples"])

    def test_invalid_row_location_is_safe(self):
        result = self.run_cli('{"private":{"events":[{"id":"private"}]}}')
        self.assertEqual(result.stderr, "Invalid events row 1.\n")

    def test_history_errors_locate_the_conflicting_row(self):
        data = load(SAMPLE, "demo")
        data["audit"].append(dict(data["audit"][1], id="private"))
        result = self.run_cli(json.dumps({"private": data}))
        self.assertEqual(result.stderr, "Invalid audit row 4.\n")
        data["memory"].append(dict(data["memory"][0], id="private"))
        result = self.run_cli(json.dumps({"private": data}))
        self.assertEqual(result.stderr, "Invalid memory row 7.\n")

    def test_fail_closed(self):
        for payload in ('{"private": {}, "private": {}}', '{"private":{"events":[{"id":"private"}]}}',
                        '{"private":{"events":[],"text":"private"}}', '[]', 'invalid'):
            result = self.run_cli(payload)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
