"""Offline replays of fictional landing evidence."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from review.landed_findings.audit import audit


HERE = Path(__file__).parent


def read(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def sample(issue):
    return [event for event in read(HERE / "events.jsonl") if event["issue"] == issue]


def run(events, eligible=("arbiter",)):
    return audit(events, eligible)["issues"][events[0]["issue"]]


class LandingTests(unittest.TestCase):
    def test_four_scenarios(self):
        events = read(HERE / "events.jsonl")
        report = audit(events + events, ["arbiter"])
        self.assertEqual(report["totals"], dict(findings=7, fixed=1, dismissed=1, verified=2,
                                                missing=4, outstanding=1, conflict=0))
        cases = report["issues"]
        table = cases["table"]
        self.assertEqual(table["final_blockers"], ["empty", "wide", "sum"])
        self.assertEqual(table["unresolved"], table["final_blockers"])
        for row in table["findings"].values():
            self.assertEqual(row["status"], "missing")
            self.assertEqual(row["needed"], "independent_disposition")
        squash = cases["squash"]
        self.assertEqual(squash["final_review"]["revision"], "s1")
        self.assertEqual(squash["landing"]["revision"], "s2")
        self.assertEqual(squash["landing"]["tip"], "s3")
        self.assertEqual(squash["findings"]["empty"]["status"], "fixed")
        self.assertEqual(cases["stale"]["findings"]["header"]["status"], "dismissed")
        self.assertEqual(cases["stale"]["final_blockers"], ["header"])
        unrelated = cases["unrelated"]["findings"]
        self.assertEqual(unrelated["empty"]["status"], "outstanding")
        self.assertEqual(unrelated["wide"]["status"], "missing")
        self.assertEqual(audit(sample("unrelated")[:-1])["totals"]["missing"], 2)
        for private in ("writer", "reader", "arbiter", "grid empty", "crash", "spelling"):
            self.assertNotIn(private, json.dumps(report))

    def test_router_sample_and_prior_decisions(self):
        cases = audit(read(HERE.parent / "events.jsonl"))["issues"]
        self.assertIn("landing", cases["late-blocker"]["missing"])
        self.assertEqual(cases["late-blocker"]["final_blockers"], ["empty-input"])
        events = read(HERE.parent / "disposition_state/events.jsonl")
        events.append(dict(issue="grid", id="merge", minute=7, kind="landed",
                           head="g1", revision="g1", subsequent=[]))
        self.assertEqual(audit(events, ["arbiter"])["totals"]["dismissed"], 2)
        events[-1]["subsequent"].append(dict(parent="g1", revision="g2", author="editor"))
        self.assertEqual(audit(events, ["arbiter"])["totals"]["missing"], 2)

    def test_alias_prior_report_and_downgrade_survive_clean_final(self):
        start, review, landing = sample("table")
        repeat = dict(review, id="again", findings=[
            dict(review["findings"][0], id="zero", same_as="empty", severity="should-fix"),
            dict(review["findings"][1], id="style", severity="nit"),
            dict(review["findings"][2], id="later", scope="out")])
        final = dict(review, id="last", verdict="clean", findings=[])
        case = run([start, review, repeat, final, landing])
        self.assertEqual(case["final_blockers"], [])
        self.assertEqual(case["unresolved"], ["empty", "wide", "sum"])
        row = case["findings"]["empty"]
        self.assertEqual(row["severity"], "blocker")
        self.assertEqual([ref["event"] for ref in row["reports"]], ["t-review", "again"])

    def test_final_blockers_use_canonical_ids(self):
        start, review, landing = sample("table")
        alias = dict(review, id="alias", findings=[
            dict(review["findings"][0], id="zero", same_as="empty")])
        case = run([start, review, alias, landing])
        self.assertEqual(case["final_blockers"], ["empty"])
        self.assertEqual(case["findings"]["empty"]["reports"][-1]["event"], "alias")

    def test_unknown_coverage_differs_from_checked_absence(self):
        start, review, landing = sample("table")
        clean = dict(review, findings=[], verdict="clean")
        self.assertEqual(run([start, clean, landing])["status"], "no_blockers")
        for event in [dict(clean, verdict=None), dict(clean, authenticated=False),
                      dict(clean, reviewer="writer"), dict(clean, verdict="changes-requested")]:
            self.assertEqual(run([start, event, landing])["status"], "missing")
        del clean["findings"]
        for events in [[start, clean, landing], [start, landing]]:
            case = run(events)
            self.assertIsNone(case["final_blockers"])
            self.assertEqual(case["status"], "missing")
        self.assertIsNone(run([start, review, dict(landing, subsequent=None)])["landing"]["tip"])

    def test_partial_reconciliation_preserves_result_but_excludes_case(self):
        events = sample("stale")
        events[1]["findings"].append(dict(id="sum", scope="in", severity="blocker", claim="Wrong sum"))
        report = audit(events, ["arbiter"])
        self.assertEqual(report["totals"]["dismissed"], 1)
        self.assertEqual(report["totals"]["verified"], 0)
        self.assertEqual(report["issues"]["stale"]["unresolved"], ["sum"])
        events[1]["findings"].pop()
        events[1]["verdict"] = None
        self.assertEqual(audit(events, ["arbiter"])["totals"]["verified"], 0)

    def test_chain_requires_head_landing_and_continuity(self):
        for patch in [dict(head="other"), dict(revision=None), dict(authenticated=False),
                      dict(subsequent=[dict(parent="other", revision="s3", author="writer")])]:
            events = sample("squash")
            events[2].update(patch)
            case = run(events)
            self.assertIsNone(case["landing"]["tip"])
            self.assertTrue(case["missing"])
            self.assertEqual(case["unresolved"], ["empty"])
        events = sample("squash")
        events[2]["subsequent"] = []
        self.assertEqual(run(events)["unresolved"], ["empty"])
        events[-1]["revision"] = "s2"
        self.assertEqual(run(events)["status"], "reconciled")

    def test_independence_across_all_roles(self):
        events = sample("squash")
        self.assertEqual(run(events, [])["unresolved"], ["empty"])
        events[2]["author"] = "integrator"
        for actor in (" WRITER ", "READER", "repairer", "integrator"):
            events[-1]["adjudicator"] = actor
            self.assertEqual(run(events, [actor])["unresolved"], ["empty"])

    def test_reviewer_can_later_write_but_cannot_adjudicate_repair(self):
        events = sample("squash")
        events[1]["reviewer"] = "repairer"
        case = run(events)
        self.assertEqual(case["missing"], [])
        self.assertEqual(case["findings"]["empty"]["retest_of"], "s-review")
        self.assertEqual(case["status"], "reconciled")
        events[-1]["adjudicator"] = "repairer"
        self.assertEqual(run(events, ["repairer"])["unresolved"], ["empty"])

    def test_insufficient_or_unrelated_proof(self):
        for patch in [dict(revision="s2"), dict(report="u-review"), dict(reason=" "),
                      dict(authenticated=None), dict(evidence=None), dict(passed=1),
                      dict(retest_of="another"), dict(evidence=dict(command="other", observed="ok")),
                      dict(evidence=dict(command="grid empty", observed="crash"))]:
            events = sample("squash")
            events[-1].update(patch)
            row = run(events)["findings"]["empty"]
            self.assertEqual(row["status"], "missing", patch)
            self.assertTrue(row["dispositions"][0]["missing"])
        events = sample("squash")
        events[1]["findings"][0]["reproducible"] = False
        self.assertEqual(run(events)["unresolved"], ["empty"])
        events = sample("unrelated")
        del events[-1]["passed"]
        self.assertEqual(audit(events, ["arbiter"])["totals"]["outstanding"], 0)

    def test_prelanding_retest_and_later_recurrence(self):
        start, review, landing, check = sample("squash")
        revision = dict(start, id="edit", kind="revised", minute=5, revision="s3")
        fixed = dict(review, id="retest", minute=5, revision="s3", findings=[],
                     fixed=[dict(id="empty", evidence=check["evidence"], passed=True,
                                 retest_of="s-review")])
        landing.update(head="s3", revision="s3", subsequent=[])
        events = [start, review, revision, fixed, landing]
        self.assertEqual(run(events)["unresolved"], ["empty"])
        self.assertEqual(run(events, ["reader"])["findings"]["empty"]["status"], "fixed")
        events.insert(-1, dict(review, minute=5, revision="s3", id="recurrence"))
        self.assertEqual(run(events, ["reader"])["findings"]["empty"]["status"], "conflict")

    def test_prelanding_uphold_needs_observed_failure_to_conflict(self):
        start, review, landing, dismissal = sample("stale")
        events = [start] + [dict(review, id="r" + str(i)) for i in range(5)]
        decision = dict(id="header", decision="uphold", reason="Check the requirement")
        events.append(dict(issue="stale", id="prior", minute=8, kind="adjudication",
                           revision="d1", adjudicator="arbiter", decisions=[decision]))
        events.append(landing)
        dismissal["report"] = "r4"
        self.assertEqual(run(events)["findings"]["header"]["status"], "missing")
        self.assertEqual(run(events + [dismissal])["status"], "reconciled")
        decision.update(passed=False, evidence=dict(command="grid empty", observed="missing header"))
        self.assertEqual(run(events)["findings"]["header"]["status"], "outstanding")
        self.assertEqual(run(events + [dismissal])["findings"]["header"]["status"], "conflict")

    def test_conflicting_decisions_do_not_count_in_either_order(self):
        events = sample("stale")
        uphold = dict(events[-1], id="d-fail", decision="uphold", passed=False)
        for decisions in [[uphold, events[-1]], [events[-1], uphold]]:
            report = audit(events[:-1] + decisions, ["arbiter"])
            self.assertEqual(report["totals"]["conflict"], 1)
            self.assertEqual(report["totals"]["verified"], 0)

    def test_invalid_histories(self):
        events = sample("squash")
        for invalid in [[], events + [dict(events[-1], decision="dismiss")],
                        events + [dict(events[2], id="another", minute=7)],
                        events[:-1] + [dict(events[-1], finding="other")],
                        events[:-1] + [dict(events[-1], revision="bad label")]]:
            with self.assertRaises(ValueError):
                audit(invalid)

    def test_cli_denies_whole_export_without_echo_in_isolated_home(self):
        events = read(HERE / "events.jsonl")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "input.jsonl"
            command = [sys.executable, "-B", "-m", "review.landed_findings.audit",
                       str(path), "--eligible", "arbiter"]
            env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT") if key in os.environ}
            env.update(HOME=directory, USERPROFILE=directory)

            def invoke():
                return subprocess.run(command, env=env, capture_output=True, text=True)

            path.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
            result = invoke()
            self.assertEqual(result.returncode, 0)
            self.assertEqual(json.loads(result.stdout), audit(events, ["arbiter"]))
            events[-1]["evidence"]["authorized"] = None
            for content in ["\n".join(map(json.dumps, events)), '{"id":"hidden","id":"other"}']:
                path.write_text(content, encoding="utf-8")
                result = invoke()
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("hidden", result.stderr)
                self.assertNotIn("grid empty", result.stderr)
            self.assertEqual(list(Path(directory).iterdir()), [path])
