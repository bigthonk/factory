"""Render the public refill replay with an isolated dashboard and home."""
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from dashboard.operations import build, readiness, report
from scheduling.idle.eligibility_replay import example


APPLE, BERRY = "demo/apple", "demo/berry"


class Readiness(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.folder = Path(home.name)
        env = patch.dict(os.environ, HOME=home.name)
        env.start()
        self.addCleanup(env.stop)
        self.snapshot, _, self.readings = example()
        self.bundle = self.snapshot.bundle
        self.source = self.bundle["projects"][BERRY]
        self.settings = dict(minute_zero="2026-02-03T11:00:00Z", as_of=60,
                             projects={BERRY: dict(bundle="queue", eligibility="gate")})
        self.gate = readiness.project_gate(self.snapshot, BERRY, self.readings)

    def save(self, name, data):
        path = self.folder / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def render(self):
        self.save("queue", self.bundle)
        self.save("gate", self.gate)
        view = report.build(self.save("settings", self.settings))
        for project in view["projects"].values():
            issues = [row[0] for row in project["rows"]]
            self.assertEqual(len(issues), len(set(issues)))
            self.assertEqual(len(issues), project["total"] or 0)
            self.assertEqual(len(issues), sum(project["counts"][status]
                                              for status in ("Eligible", "Excluded", "Unknown")))
        return view["projects"][BERRY], build.render(view)

    def test_all_held_despite_free_slot(self):
        last = self.snapshot.backlog[-1]
        self.readings[last.scope] = replace(self.readings[last.scope], state="quota_exhausted")
        self.gate = readiness.project_gate(self.snapshot, BERRY, self.readings)
        project, page = self.render()
        self.assertEqual(project["depth"], "0")
        for text in ('Unclaimed eligible issues</span> <span class="value">0',
                     'Free build slots</span> <span class="value">1',
                     "25 observed = 0 confirmed eligible + 25 excluded + 0 unknown",
                     "<caption>demo/berry · Overlapping reasons by issue</caption>",
                     '<th scope="col">Distinct issues</th>',
                     '<th scope="row">Provider quota holds</th><td>25</td>',
                     "<summary>Reasons for 25 distinct issues</summary>"):
            self.assertIn(text, page)
        self.assertNotIn("proposal-", page)

    def test_depth_ignores_slots_and_batch_conflicts(self):
        first = self.snapshot.backlog[0]
        self.readings[first.scope] = replace(self.readings[first.scope], state="available")
        self.source["dispatcher"]["data"]["tasks"][0]["writes"] = ["parts/1"]
        snapshot = replace(self.snapshot, build_slots=0, review_slots=None)
        self.gate = readiness.project_gate(snapshot, BERRY, self.readings)
        self.gate["backlog"] *= 3
        project, page = self.render()
        self.assertEqual(project["depth"], "25")
        self.assertIn("25 observed = 25 confirmed eligible + 0 excluded + 0 unknown", page)
        self.assertIn('Free build slots</span> <span class="value">0', page)
        self.assertIn('Free review slots</span> <span class="value">Unknown', page)
        self.assertEqual(page.count("<bdi>work-00</bdi>"), 1)

    def test_mixed_ownership_and_projects(self):
        self.settings["projects"][APPLE] = dict(bundle="queue", eligibility="apple")
        self.save("apple", readiness.project_gate(self.snapshot, APPLE, self.readings))
        apple = self.bundle["projects"][APPLE]
        apple["queue"]["data"]["work-00"] = "approval_required"
        apple["prs"]["data"] *= 2
        apple["assignments"]["data"] *= 2
        self.source["prs"]["data"] = [dict(id="change", issue="work-24",
                                            reads=[], writes=["parts/23"])]
        project, page = self.render()
        self.assertEqual(project["depth"], "0")
        self.assertEqual(project["facets"]["Ownership collisions"], "1")
        self.assertIn("Scope overlaps a claim", page)
        self.assertEqual(page.count("<bdi>work-00</bdi>"), 2)
        self.assertIn("11 observed = 0 confirmed eligible + 11 excluded + 0 unknown", page)
        for key, count in (("Ownership collisions", 11), ("Active PRs", 2),
                           ("Pending resumes", 11), ("Policy holds", 1)):
            self.assertIn(f'<th scope="row">{key}</th><td>{count}</td>', page)
        self.assertIn("Already assigned or claimed / Open pull request / Approval required"
                      " / Pending resume / Provider quota held", page)

    def test_missing_invalid_stale_and_mismatched_decisions(self):
        for gate in (None, {}, dict(self.gate, project=APPLE), dict(self.gate, observed=59),
                     dict(self.gate, observed=61), dict(self.gate, observed=None),
                     dict(self.gate, backlog=None), dict(self.gate, resumes=None)):
            with self.subTest(gate=gate):
                self.save("unused", gate)
                self.settings["projects"][BERRY]["eligibility"] = "unused"
                project, page = self.render()
                self.assertEqual(project["depth"], "Unknown")
                self.assertIn('Unclaimed eligible issues</span> <span class="value">Unknown', page)
                self.assertIn("work-24</bdi> · <strong>Unknown", page)
        del self.settings["projects"][BERRY]["eligibility"]
        project, page = self.render()
        self.assertEqual(project["counts"]["Unknown"], 25)
        self.assertIn("Eligibility</strong> · Missing source", page)

    def test_stale_partial_and_missing_inventory(self):
        self.source["prs"]["observed"] = 56
        project, page = self.render()
        self.assertIn("4 min old · stale", page)
        self.assertIn("25 observed = 0 confirmed eligible + 0 excluded + 25 unknown", page)
        self.assertEqual(project["depth"], "Unknown")
        self.assertEqual(project["facets"]["Active PRs"], "Unknown")
        self.source["prs"]["observed"] = 57
        self.assertEqual(self.render()[0]["depth"], "1")
        self.source["assignments"]["complete"] = False
        self.assertEqual(self.render()[0]["depth"], "Unknown")
        self.source["queue"] = None
        self.assertIn("Queue coverage unknown", self.render()[1])
        self.settings["projects"][BERRY]["bundle"] = "absent"
        self.assertIsNone(self.render()[0]["total"])

    def test_ambiguous_hold_is_distinct_from_unknown_approval(self):
        queue = self.source["queue"]["data"]
        queue["work-24"] = "ambiguous"
        project, page = self.render()
        self.assertEqual(project["depth"], "0")
        self.assertEqual(project["facets"]["Policy holds"], "1")
        self.assertIn("work-24</bdi> · <strong>Excluded</strong> · Ambiguous", page)
        queue["work-24"] = None
        project, page = self.render()
        self.assertEqual(project["depth"], "Unknown")
        self.assertEqual(project["facets"]["Policy holds"], "Unknown")
        self.assertIn("work-24</bdi> · <strong>Unknown</strong> · Approval unknown", page)

    def test_gaps_and_contradictory_duplicates(self):
        self.gate["backlog"].pop(0)
        self.gate["backlog"][0]["reason"] = "unknown"
        project, page = self.render()
        self.assertEqual(project["depth"], "At least 1")
        self.assertIn("25 observed = 1 confirmed eligible + 22 excluded + 2 unknown", page)
        self.gate["backlog"].append(dict(issue="work-24", reason="denied"))
        project, page = self.render()
        self.assertEqual(project["depth"], "Unknown")
        self.assertIn("Conflicting eligibility decisions", page)

    def test_empty_and_project_scoped_output(self):
        self.source["queue"]["data"] = {}
        self.gate["backlog"] = []
        self.assertEqual(self.render()[0]["depth"], "0")
        self.source["queue"]["data"]["<img>"] = "blocked"
        project, page = self.render()
        self.assertIn("&lt;img&gt;", page)
        for hidden in ("<img>", APPLE, "work-00", "proposal-", "parts/", "limited", str(self.folder)):
            self.assertNotIn(hidden, page)
        self.assertEqual(project["total"], 1)
