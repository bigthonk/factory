"""Offline replay of the decision chain and smaller synthetic graphs."""
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scheduling.dependency_frontier.frontier import frontier


REPOS = ["demo/product"]
BASE, MODEL, SERVICE, UI, REPLAY, JOIN = [f"demo/product#{i}" for i in range(1075, 1081)]
OTHER = "demo/library#1075"


def sample():
    return json.loads(Path(__file__).with_name("decision_review.json").read_text())


def snapshot(graph):
    return dict(queue=[dict(issue=i, requires=deps, priority=1, approved=True, providers=["oak"])
                       for i, deps in graph.items()],
                completed=[], held_providers=[], outcomes={i: "open" for i in graph})


def land(data, *issues):
    for issue in issues:
        data["outcomes"][issue] = "landed"
        data["completed"].append(issue)


class FrontierTests(unittest.TestCase):
    def test_decision_review_chain(self):
        data = sample()
        for root, count, releases in [(BASE, 5, [MODEL]), (MODEL, 4, [SERVICE]),
                                      (SERVICE, 3, [UI, REPLAY])]:
            result = frontier(data, REPOS)
            self.assertFalse(result["unknown"])
            self.assertEqual(result["distinct_downstream"], count)
            self.assertEqual(result["roots"], {root: dict(downstream=count, releases=releases)})
            self.assertEqual(result["most_downstream"], [root])
            land(data, root)
        result = frontier(data, REPOS)
        self.assertEqual(result["roots"], {i: dict(downstream=1, releases=[]) for i in (UI, REPLAY)})
        self.assertEqual(result["most_downstream"], [UI, REPLAY])
        self.assertEqual(result["distinct_downstream"], 1)
        self.assertEqual(result["issues"][UI]["priority"], 0)
        self.assertEqual(result["issues"][REPLAY]["priority"], 2)
        land(data, REPLAY)
        self.assertEqual(frontier(data, REPOS)["roots"][UI]["releases"], [JOIN])
        land(data, UI)
        self.assertEqual(frontier(data, REPOS)["roots"], {JOIN: dict(downstream=0, releases=[])})
        land(data, JOIN)
        self.assertEqual(frontier(data, REPOS)["roots"], {})

    def test_incomplete_service_never_frees_either_branch(self):
        data = sample()
        land(data, BASE, MODEL)
        for status in ("in_progress", "closed_without_landing", "merged_elsewhere", "landed"):
            with self.subTest(status=status):
                data["outcomes"][SERVICE] = status
                result = frontier(data, REPOS)
                self.assertFalse(result["unknown"])
                self.assertEqual(result["roots"], {})
                reason = "unverified_landing" if status == "landed" else status
                for child in (UI, REPLAY):
                    self.assertIn(reason, result["issues"][child]["holds"])
                self.assertTrue(result["issues"][JOIN]["excluded"])
        data["completed"].append(SERVICE)
        data["outcomes"][SERVICE] = "reopened"
        result = frontier(data, REPOS)
        self.assertTrue(result["unknown"])
        self.assertIn("completion_conflict", result["issues"][SERVICE]["unknowns"])
        self.assertEqual(result["roots"], {})

    def test_diamond_counts_join_once_and_does_not_reprioritize(self):
        data = snapshot({BASE: [], SERVICE: [], UI: [SERVICE, SERVICE], REPLAY: [SERVICE],
                         JOIN: [UI, REPLAY]})
        data["queue"][0]["priority"] = 0
        original = copy.deepcopy(data)
        result = frontier(data, REPOS)
        self.assertEqual(data, original)
        self.assertEqual(result["roots"][SERVICE], dict(downstream=3, releases=[UI, REPLAY]))
        self.assertEqual(result["roots"][BASE]["downstream"], 0)
        self.assertEqual(result["most_downstream"], [SERVICE])
        self.assertEqual(result["distinct_downstream"], 3)
        self.assertEqual(result["issues"][BASE]["priority"], 0)
        data["queue"].reverse()
        self.assertEqual(frontier(data, REPOS), result)

    def test_cycles_tails_and_healthy_sibling(self):
        data = snapshot({BASE: [], MODEL: [BASE, SERVICE], SERVICE: [MODEL], UI: [SERVICE],
                         REPLAY: [BASE], JOIN: [JOIN]})
        result = frontier(data, REPOS)
        self.assertEqual(result["roots"], {BASE: dict(downstream=1, releases=[REPLAY])})
        rows = result["issues"]
        self.assertEqual(rows[MODEL]["cycle"], [MODEL, SERVICE, MODEL])
        self.assertEqual(rows[JOIN]["cycle"], [JOIN, JOIN])
        self.assertIsNone(rows[UI]["cycle"])
        self.assertTrue(rows[UI]["excluded"])
        self.assertFalse(result["unknown"])

    def test_held_root_partial_provider_hold_and_approval(self):
        data = sample()
        data["held_providers"].append("oak")
        result = frontier(data, REPOS)
        self.assertFalse(result["unknown"])
        self.assertEqual(result["roots"], {})
        self.assertEqual(result["issues"][BASE]["holds"], ["provider_hold"])
        self.assertEqual(result["issues"][JOIN]["providers"], ["elm", "pine"])
        self.assertEqual(result["issues"][JOIN]["eligible"], ["pine"])
        data["held_providers"] = []
        data["queue"][1]["approved"] = False
        result = frontier(data, REPOS)
        self.assertEqual(result["issues"][MODEL]["holds"], ["approval_hold"])
        self.assertEqual(result["roots"][BASE]["downstream"], 0)
        self.assertEqual(result["most_downstream"], [])

    def test_unknown_differs_from_known_empty_or_denied(self):
        empty = snapshot({})
        self.assertFalse(frontier(empty, REPOS)["unknown"])
        self.assertIsNone(frontier(dict(empty, queue=None), REPOS)["roots"])
        data = snapshot({BASE: []})
        data["queue"][0]["providers"] = []
        result = frontier(data, REPOS)
        self.assertEqual(result["issues"][BASE]["holds"], ["no_allowed_provider"])
        self.assertFalse(result["unknown"])
        for field in ("providers", "requires", "approved", "priority"):
            row = dict(data["queue"][0], providers=["pine"])
            row[field] = None
            result = frontier(dict(data, queue=[row]), REPOS)
            self.assertIn(field + "_unknown", result["issues"][BASE]["unknowns"])
            self.assertEqual(result["roots"], {})
        for field in ("held_providers", "outcomes", "completed"):
            data = snapshot({BASE: []})
            data[field] = None
            result = frontier(data, REPOS)
            self.assertEqual(result["missing_sources"], [field])
            self.assertTrue(result["unknown"])
            self.assertEqual(result["roots"], {})
        missing_entry = frontier(dict(snapshot({BASE: []}), outcomes={}), REPOS)
        self.assertEqual(missing_entry["missing_sources"], [])
        self.assertIn("outcome_unknown", missing_entry["issues"][BASE]["unknowns"])

    def test_inaccessible_reference_is_redacted_and_rows_cannot_expand_scope(self):
        data = snapshot({BASE: [], UI: [BASE, OTHER]})
        result = frontier(data, REPOS)
        self.assertTrue(result["unknown"])
        self.assertIn("inaccessible_predecessor", result["issues"][UI]["unknowns"])
        self.assertNotIn("library", json.dumps(result))
        self.assertEqual(result["roots"][BASE]["downstream"], 0)
        allowed = REPOS + ["demo/library"]
        self.assertIn("predecessor_unknown", frontier(data, allowed)["issues"][UI]["unknowns"])
        data["outcomes"][OTHER] = "open"
        self.assertIn("missing_declaration", frontier(data, allowed)["issues"][UI]["unknowns"])
        land(data, OTHER)
        self.assertEqual(frontier(data, allowed)["roots"][BASE]["releases"], [UI])
        for invalid in (data, dict(data, completed=[]), dict(data, outcomes={}),
                        snapshot({OTHER: []})):
            with self.assertRaises(ValueError):
                frontier(invalid, REPOS)

    def test_reject_malformed_or_duplicate_declarations(self):
        data = snapshot({BASE: []})
        row = data["queue"][0]
        for queue in ([row, row], [dict(row, priority=True)], [dict(row, approved=1)],
                      [dict(row, requires=["#1"])], [dict(row, providers="oak")],
                      [dict(row, depends=[])]):
            with self.assertRaises(ValueError):
                frontier(dict(data, queue=queue), REPOS)
        with self.assertRaises(ValueError):
            frontier(dict(data, outcomes={BASE: "closed"}), REPOS)

    def test_cli_requires_scope_and_rejects_duplicate_keys_without_echoing_input(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "input.json"

            def run(*args):
                return subprocess.run([sys.executable, "-m", "scheduling.dependency_frontier",
                                       str(path), *args], capture_output=True, text=True,
                                      env=dict(os.environ, HOME=home, PYTHONNOUSERSITE="1"))

            path.write_text(json.dumps(sample()))
            self.assertEqual(run().returncode, 2)
            result = run("--repo", REPOS[0])
            self.assertEqual(result.returncode, 0)
            self.assertEqual(json.loads(result.stdout), frontier(sample(), REPOS))
            for text in ('{"library":1,"library":2}', json.dumps(snapshot({OTHER: []}))):
                path.write_text(text)
                result = run("--repo", REPOS[0])
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("library", result.stderr)
                self.assertNotIn(home, result.stderr)
