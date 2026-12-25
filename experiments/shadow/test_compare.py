import ast
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from compare import HERE, compare, needs_attention

SOURCE = HERE / "compare.py"
# Runs the script and exits with BLOCKED at the first write, network connection or child process.
# The code is distinct from the script's own, so a late write cannot pass as an ordinary result.
BLOCKED = 77
GUARD = f"""
import os, runpy, sys
def guard(event, args):
    writes = event == "open" and (set(str(args[1] or "r")) & set("wax+") or args[2] & 3)
    blocked = ("socket.", "subprocess.", "os.", "shutil.", "ctypes.")
    if writes or (event.startswith(blocked) and event not in ("os.listdir", "os.scandir")):
        os._exit({BLOCKED})
script, *rest = sys.argv[1:]
sys.argv = [script, *rest]
sys.addaudithook(guard)
runpy.run_path(script, run_name="__main__")
"""


def assign(key, issue="A", **changes):
    row = dict(id=key, snapshot="s", minute=1, issue=issue, kind="assign", worker="worker-1",
               policy="independent review", budget=5, evidence=["ready"])
    return dict(row, **changes)


def defer(key, issue="A", **changes):
    row = dict(id=key, snapshot="s", minute=1, issue=issue, kind="defer", reason="blocked", evidence=["ready"])
    return dict(row, **changes)


def queue(*issues, **changes):
    tasks = [dict(dict(issue=issue, blocked_by=[], claims=[], evidence=["ready"]), **changes) for issue in issues]
    return dict(id="s", minute=0, tasks=tasks)


def categories(existing, proposed, tolerance=0):
    report = compare(queue("A"), [existing], [proposed], tolerance)
    return [row["category"] for row in report["differences"]]


class FixtureTests(unittest.TestCase):
    def run_script(self, *args):
        return subprocess.run([sys.executable, "-B", str(SOURCE), *map(str, args)], capture_output=True, text=True)

    def test_matching_control(self):
        result = self.run_script("--proposed", HERE / "proposed-control.jsonl")
        self.assertEqual(result.stdout, (HERE / "expected-control.json").read_text(encoding="utf-8"))
        self.assertEqual(result.returncode, 0)

    def test_intentional_divergences(self):
        result = self.run_script()
        self.assertEqual(result.stdout, (HERE / "expected-divergent.json").read_text(encoding="utf-8"))
        self.assertEqual(result.returncode, 1)

    def test_fixture_covers_every_category_and_flag(self):
        report = json.loads((HERE / "expected-divergent.json").read_text(encoding="utf-8"))
        self.assertEqual({row["category"] for row in report["differences"]},
                         {"eligibility", "ownership", "policy", "budget", "timing"})
        self.assertEqual({row["flag"] for row in report["flags"]},
                         {"duplicate claim", "missed blocker", "absent evidence"})

    def test_unusable_input_is_not_a_result(self):
        same = HERE / "existing.jsonl"
        for args in (("--proposed", HERE / "missing.jsonl"), ("--proposed", HERE / "snapshot.json"),
                     ("--proposed", same), ("--tolerance", "-1")):
            result = self.run_script(*args)
            self.assertEqual((result.returncode, result.stdout), (2, ""), args)
            self.assertIn("cannot compare", result.stderr)

    def test_parse_errors_name_the_file_and_line(self):
        with tempfile.TemporaryDirectory() as folder:
            stream = Path(folder, "stream.jsonl")
            first = json.dumps(assign("p")).encode()
            for name, second in {"blank line": b"\n", "deep nesting": b"[" * 200000, "not UTF-8": b'"\xff"',
                                 "repeated key": b'{"budget": 35, "budget": 20}'}.items():
                with self.subTest(name):
                    stream.write_bytes(first + b"\n" + second)
                    result = self.run_script("--proposed", stream)
                    self.assertEqual((result.returncode, result.stdout), (2, ""))
                    self.assertIn("stream.jsonl line 2", result.stderr)

    def test_a_repeated_key_cannot_hide_a_claim(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "snapshot.json")
            text = (HERE / "snapshot.json").read_text(encoding="utf-8")
            path.write_text(text.replace('"claims": ["worker-2"]', '"claims": ["worker-2"], "claims": []'), encoding="utf-8")
            result = self.run_script("--snapshot", path)
            self.assertEqual((result.returncode, result.stdout), (2, ""))
            self.assertIn("repeated key", result.stderr)


class DifferenceTests(unittest.TestCase):
    def test_each_category_alone(self):
        base = assign("e")
        self.assertEqual(categories(base, assign("p")), [])
        self.assertEqual(categories(base, defer("p")), ["eligibility"])
        self.assertEqual(categories(base, assign("p", worker="worker-2")), ["ownership"])
        self.assertEqual(categories(base, assign("p", policy="self review")), ["policy"])
        self.assertEqual(categories(base, assign("p", budget=6)), ["budget"])
        self.assertEqual(categories(base, assign("p", minute=2)), ["timing"])

    def test_several_categories_on_one_issue(self):
        other = assign("p", worker="worker-2", policy="self review", budget=6, minute=2)
        self.assertEqual(categories(assign("e"), other), ["ownership", "policy", "budget", "timing"])

    def test_deferral_reasons_differ(self):
        self.assertEqual(categories(defer("e"), defer("p", reason="budget")), ["eligibility"])

    def test_tolerance_is_inclusive(self):
        self.assertEqual(categories(assign("e"), assign("p", minute=3), tolerance=2), [])
        self.assertEqual(categories(assign("e"), assign("p", minute=4), tolerance=2), ["timing"])

    def test_missing_decisions_stay_visible(self):
        report = compare(queue("A", "B"), [assign("e")], [])
        self.assertEqual(report["differences"],
                         [dict(issue="A", category="eligibility", existing="assign", proposed="no decision")])
        self.assertEqual(report["undecided"], ["B"])
        self.assertTrue(needs_attention(compare(queue("A"), [], [])))


class FlagTests(unittest.TestCase):
    def flags(self, snapshot, existing, proposed):
        return [(row["stream"], row["flag"], row["decision"]) for row in compare(snapshot, existing, proposed)["flags"]]

    def test_a_shared_mistake_matches_but_is_flagged(self):
        report = compare(queue("A", blocked_by=["Z"]), [assign("e")], [assign("p")])
        self.assertEqual((report["matching"], report["differences"]), (["A"], []))
        self.assertEqual([row["stream"] for row in report["flags"]], ["existing", "proposed"])
        self.assertTrue(needs_attention(report))

    def test_claims(self):
        claimed = queue("A", claims=["worker-1"])
        self.assertEqual(self.flags(claimed, [defer("e")], [assign("p")]), [("proposed", "duplicate claim", "p")])
        repeated = [assign("p1"), assign("p2", worker="worker-2", minute=2)]
        self.assertEqual(self.flags(queue("A"), [assign("e")], repeated), [("proposed", "duplicate claim", "p2")])

    def test_both_dispatchers_naming_one_issue_is_not_a_duplicate(self):
        self.assertEqual(self.flags(queue("A"), [assign("e")], [assign("p")]), [])

    def test_a_blocked_deferral_is_not_a_missed_blocker(self):
        self.assertEqual(self.flags(queue("A", blocked_by=["Z"]), [defer("e")], [defer("p")]), [])

    def test_evidence(self):
        proposed = [defer("p1", evidence=[]), assign("p2", "B", evidence=["ready", "invented"])]
        report = compare(queue("A", "B"), [defer("e1"), assign("e2", "B")], proposed)
        self.assertEqual([(row["decision"], row["flag"], row["detail"]) for row in report["flags"]],
                         [("p1", "absent evidence", "nothing cited"),
                          ("p2", "absent evidence", "not in snapshot: invented")])


class InputTests(unittest.TestCase):
    def test_retries(self):
        once = compare(queue("A"), [assign("e")], [assign("p")])
        self.assertEqual(compare(queue("A"), [assign("e")] * 2, [assign("p")] * 2), once)

    def test_rejected_decisions(self):
        missing = assign("p")
        del missing["evidence"]
        cases = {
            "another snapshot": [assign("p", snapshot="t")],
            "unknown issue": [assign("p", "Q")],
            "before the snapshot": [assign("p", minute=0)],
            "out of order": [assign("p1", minute=3), assign("p2", "B", minute=2)],
            "conflicting ID": [assign("p"), assign("p", worker="worker-2")],
            "changed its mind": [defer("p1"), assign("p2")],
            "deferred after assigning": [assign("p1"), defer("p2")],
            "unknown kind": [assign("p", kind="merge")],
            "unhashable kind": [assign("p", kind=[])],
            "missing field": [missing],
            "extra field": [assign("p", note="x")],
            "boolean minute": [assign("p", minute=True)],
            "negative budget": [assign("p", budget=-1)],
            "empty worker": [assign("p", worker="")],
            "evidence is not text": [assign("p", evidence=[1])],
            "not an object": [["p"]],
        }
        snapshot = dict(queue("A", "B"), minute=1)
        for name, events in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                compare(snapshot, [], events)

    def test_rejected_snapshots(self):
        for name, snapshot in {
            "empty": queue(),
            "repeated issue": queue("A", "A"),
            "claims is not a list": queue("A", claims="worker-1"),
            "missing field": dict(id="s", tasks=[]),
            "not an object": [],
        }.items():
            with self.subTest(name), self.assertRaises(ValueError):
                compare(snapshot, [], [])


class ReadOnlyTests(unittest.TestCase):
    def test_imports(self):
        found = set()
        for node in ast.walk(ast.parse(SOURCE.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                found.update(name.name for name in node.names)
            elif isinstance(node, ast.ImportFrom):
                found.add(node.module)
        self.assertEqual(found, {"argparse", "json", "pathlib", "sys"})

    def guarded(self, script, *args):
        command = [sys.executable, "-B", "-c", GUARD, str(script), *map(str, args)]
        return subprocess.run(command, capture_output=True, text=True)

    def test_a_run_writes_nothing_and_contacts_nothing(self):
        for name, code in {"control": 0, "divergent": 1}.items():
            with self.subTest(name):
                result = self.guarded(SOURCE, "--proposed", HERE / f"proposed-{name}.jsonl")
                self.assertEqual(result.stdout, (HERE / f"expected-{name}.json").read_text(encoding="utf-8"))
                self.assertEqual((result.returncode, result.stderr), (code, ""))

    def test_the_guard_works(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder, "written")
            for name, code in {
                "write": f"open({str(target)!r}, 'w')",
                "process": "import subprocess, sys; subprocess.run([sys.executable, '-V'])",
                "network": "import socket; socket.socket()",
            }.items():
                with self.subTest(name):
                    script = Path(folder, name + ".py")
                    script.write_text(code, encoding="utf-8")
                    self.assertEqual(self.guarded(script).returncode, BLOCKED)
            self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
